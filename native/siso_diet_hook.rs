#![forbid(unsafe_code)]

use std::collections::{BTreeMap, HashMap};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{self, Command, Stdio};
use std::time::Instant;

const VERSION: &str = "siso-diet-hook 1.0";
const EVENT: &str = "PreToolUse";
const RAW_MARKER: &str = "SISO_DIET_RAW=1";
const MAX_LINES: usize = 300;
const MAX_BYTES: u64 = 16 * 1024;
const SIG_BYTES: u64 = 200 * 1024;
const COUNT_BYTES: u64 = 8 * 1024 * 1024;

const CREATE_REASON: &str = "Register owner/repo in steps/repo-map/repo-homes.tsv first, or set SISO_ALLOW_REPO_CREATE=1 and SISO_REPO_CREATE_REASON='R2 public export'. R1 tenant/access, R2 visibility, R3 data, R4 patched fork/custody, R5 live source until cutover.";

const DOC: &str = r#"siso-diet-hook: Claude Code PreToolUse context-diet router (stdin JSON -> stdout JSON, always exit 0).

  Bash : a single plain test/lint/build command (pytest, python3 -m unittest, node --test, npm test, npm run verify,
         cargo test, go test, tsc, oxlint, ...) is rewritten to `quiet-pass -- <cmd>`: one line on PASS; on FAIL the
         file:line lines, the tail, `log: <path>` and the exact exit code. Pipes, redirects, heredocs, subshells,
         chains and background jobs are never touched.
  Grep : suggest codegraph for symbol lookups. Bash PR views get a factory pr hint.
  Read : a whole-file Read of a code file over 300 lines / 16 KB gets a non-blocking slice hint. Never blocks.
  Raw  : SISO_DIET_RAW=1 (env or in the command) bypasses diet rules. Repository creation still requires registration or an R1–R5 override.

Usage: siso-diet-hook            (hook mode, reads the PreToolUse payload on stdin)
       siso-diet-hook --router   (sanitized Claude/Codex router mode; never forwards deny/ask/block)
       siso-diet-hook --agy      (Antigravity PreToolUse hook mode)
       siso-diet-hook --agy-drain(Antigravity PreInvocation hint drain mode)
       siso-diet-hook --no-spill (disable Rule C siso-spill rewrites)
       siso-diet-hook --snippet  (print the opt-in ~/.claude/settings.json hook block)
       siso-diet-hook --bench [N](measure hook startup + decision latency in ms)
       siso-diet-hook --version  (print version)
Never logs or stores commands, paths or file contents. Fails open on any error."#;

// ============================================================================
// Minimal zero-dependency RFC 8259 JSON parser & deterministic serializer
// ============================================================================

#[derive(Clone, Debug, PartialEq)]
enum Json {
    Null,
    Bool(bool),
    Num(String),
    Str(String),
    Arr(Vec<Json>),
    Obj(BTreeMap<String, Json>),
}

impl Json {
    fn as_obj(&self) -> Option<&BTreeMap<String, Json>> {
        match self {
            Json::Obj(m) => Some(m),
            _ => None,
        }
    }

    fn as_obj_mut(&mut self) -> Option<&mut BTreeMap<String, Json>> {
        match self {
            Json::Obj(m) => Some(m),
            _ => None,
        }
    }

    fn as_str(&self) -> Option<&str> {
        match self {
            Json::Str(s) => Some(s.as_str()),
            _ => None,
        }
    }

    fn is_truthy(&self) -> bool {
        match self {
            Json::Null => false,
            Json::Bool(b) => *b,
            Json::Num(n) => n.parse::<f64>().map(|v| v != 0.0).unwrap_or(false),
            Json::Str(s) => !s.is_empty(),
            Json::Arr(a) => !a.is_empty(),
            Json::Obj(o) => !o.is_empty(),
        }
    }

    fn get(&self, k: &str) -> Option<&Json> {
        self.as_obj()?.get(k)
    }

    fn to_json_string(&self, spaced: bool) -> String {
        let mut out = String::new();
        self.write_json(&mut out, spaced);
        out
    }

    fn write_json(&self, out: &mut String, spaced: bool) {
        match self {
            Json::Null => out.push_str("null"),
            Json::Bool(true) => out.push_str("true"),
            Json::Bool(false) => out.push_str("false"),
            Json::Num(s) => out.push_str(s),
            Json::Str(s) => write_json_str(out, s),
            Json::Arr(arr) => {
                out.push('[');
                for (i, item) in arr.iter().enumerate() {
                    if i > 0 {
                        out.push_str(if spaced { ", " } else { "," });
                    }
                    item.write_json(out, spaced);
                }
                out.push(']');
            }
            Json::Obj(map) => {
                out.push('{');
                for (i, (k, v)) in map.iter().enumerate() {
                    if i > 0 {
                        out.push_str(if spaced { ", " } else { "," });
                    }
                    write_json_str(out, k);
                    out.push_str(if spaced { ": " } else { ":" });
                    v.write_json(out, spaced);
                }
                out.push('}');
            }
        }
    }
}

fn write_json_str(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let code = c as u32;
                out.push_str(&format!("\\u{:04x}", code));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

struct JsonParser<'a> {
    bytes: &'a [u8],
    pos: usize,
    depth: usize,
}

impl<'a> JsonParser<'a> {
    fn parse(input: &'a str) -> Result<Json, ()> {
        let mut p = Self {
            bytes: input.as_bytes(),
            pos: 0,
            depth: 0,
        };
        p.skip_ws();
        let val = p.parse_value()?;
        p.skip_ws();
        if p.pos != p.bytes.len() {
            return Err(());
        }
        Ok(val)
    }

    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b' ' | b'\t' | b'\r' | b'\n' => self.pos += 1,
                _ => break,
            }
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn parse_value(&mut self) -> Result<Json, ()> {
        self.skip_ws();
        if self.depth > 128 {
            return Err(());
        }
        match self.peek().ok_or(())? {
            b'n' => self.expect_bytes(b"null").map(|_| Json::Null),
            b't' => self.expect_bytes(b"true").map(|_| Json::Bool(true)),
            b'f' => self.expect_bytes(b"false").map(|_| Json::Bool(false)),
            b'"' => self.parse_string().map(Json::Str),
            b'[' => self.parse_array(),
            b'{' => self.parse_object(),
            b'-' | b'0'..=b'9' => self.parse_number(),
            _ => Err(()),
        }
    }

    fn expect_bytes(&mut self, lit: &[u8]) -> Result<(), ()> {
        if self.bytes[self.pos..].starts_with(lit) {
            self.pos += lit.len();
            Ok(())
        } else {
            Err(())
        }
    }

    fn parse_string(&mut self) -> Result<String, ()> {
        if self.peek() != Some(b'"') {
            return Err(());
        }
        self.pos += 1;
        let mut out = String::new();
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b == b'"' {
                self.pos += 1;
                return Ok(out);
            }
            if b == b'\\' {
                self.pos += 1;
                let esc = *self.bytes.get(self.pos).ok_or(())?;
                self.pos += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'b' => out.push('\x08'),
                    b'f' => out.push('\x0c'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' => {
                        let u1 = self.parse_hex4()?;
                        if (0xD800..=0xDBFF).contains(&u1) {
                            if !self.bytes[self.pos..].starts_with(b"\\u") {
                                return Err(());
                            }
                            self.pos += 2;
                            let u2 = self.parse_hex4()?;
                            if !(0xDC00..=0xDFFF).contains(&u2) {
                                return Err(());
                            }
                            let cp = 0x10000 + (((u1 as u32 - 0xD800) << 10) | (u2 as u32 - 0xDC00));
                            out.push(char::from_u32(cp).ok_or(())?);
                        } else if (0xDC00..=0xDFFF).contains(&u1) {
                            return Err(());
                        } else {
                            out.push(char::from_u32(u1 as u32).ok_or(())?);
                        }
                    }
                    _ => return Err(()),
                }
            } else if b < 0x20 {
                return Err(());
            } else {
                let rest = std::str::from_utf8(&self.bytes[self.pos..]).map_err(|_| ())?;
                let ch = rest.chars().next().ok_or(())?;
                out.push(ch);
                self.pos += ch.len_utf8();
            }
        }
        Err(())
    }

    fn parse_hex4(&mut self) -> Result<u16, ()> {
        if self.pos + 4 > self.bytes.len() {
            return Err(());
        }
        let s = std::str::from_utf8(&self.bytes[self.pos..self.pos + 4]).map_err(|_| ())?;
        let v = u16::from_str_radix(s, 16).map_err(|_| ())?;
        self.pos += 4;
        Ok(v)
    }

    fn parse_number(&mut self) -> Result<Json, ()> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        match self.peek().ok_or(())? {
            b'0' => self.pos += 1,
            b'1'..=b'9' => {
                self.pos += 1;
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err(()),
        }
        if self.peek() == Some(b'.') {
            self.pos += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(());
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(());
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        let s = std::str::from_utf8(&self.bytes[start..self.pos]).map_err(|_| ())?;
        Ok(Json::Num(s.to_string()))
    }

    fn parse_array(&mut self) -> Result<Json, ()> {
        self.pos += 1;
        self.depth += 1;
        self.skip_ws();
        let mut items = Vec::new();
        if self.peek() == Some(b']') {
            self.pos += 1;
            self.depth -= 1;
            return Ok(Json::Arr(items));
        }
        loop {
            items.push(self.parse_value()?);
            self.skip_ws();
            match self.peek().ok_or(())? {
                b',' => self.pos += 1,
                b']' => {
                    self.pos += 1;
                    self.depth -= 1;
                    return Ok(Json::Arr(items));
                }
                _ => return Err(()),
            }
        }
    }

    fn parse_object(&mut self) -> Result<Json, ()> {
        self.pos += 1;
        self.depth += 1;
        self.skip_ws();
        let mut map = BTreeMap::new();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            self.depth -= 1;
            return Ok(Json::Obj(map));
        }
        loop {
            self.skip_ws();
            let key = self.parse_string()?;
            self.skip_ws();
            if self.peek() != Some(b':') {
                return Err(());
            }
            self.pos += 1;
            let val = self.parse_value()?;
            map.insert(key, val);
            self.skip_ws();
            match self.peek().ok_or(())? {
                b',' => self.pos += 1,
                b'}' => {
                    self.pos += 1;
                    self.depth -= 1;
                    return Ok(Json::Obj(map));
                }
                _ => return Err(()),
            }
        }
    }
}

fn empty_obj() -> Json {
    Json::Obj(BTreeMap::new())
}

fn hint(message: &str) -> Json {
    let mut inner = BTreeMap::new();
    inner.insert("hookEventName".to_string(), Json::Str(EVENT.to_string()));
    inner.insert(
        "additionalContext".to_string(),
        Json::Str(message.to_string()),
    );
    let mut outer = BTreeMap::new();
    outer.insert("hookSpecificOutput".to_string(), Json::Obj(inner));
    Json::Obj(outer)
}

// ============================================================================
// POSIX shlex (matching Python's shlex.split & shlex.shlex(posix=True, ...))
// ============================================================================

fn shlex_lex(
    s: &str,
    whitespace: &str,
    punct: &str,
    commenters: &str,
) -> Result<Vec<String>, ()> {
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    let mut i = 0;
    let mut tokens: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut in_token = false;
    let mut quote: Option<char> = None;

    while i < n {
        let ch = chars[i];
        if let Some(q) = quote {
            if q == '\'' {
                if ch == '\'' {
                    quote = None;
                } else {
                    cur.push(ch);
                }
                i += 1;
            } else {
                // Double quote: only \" and \\ remove the backslash (Python shlex posix=True)
                if ch == '\\' {
                    if i + 1 >= n {
                        return Err(());
                    }
                    let nxt = chars[i + 1];
                    if nxt == '"' || nxt == '\\' {
                        cur.push(nxt);
                    } else {
                        cur.push('\\');
                        cur.push(nxt);
                    }
                    i += 2;
                } else if ch == '"' {
                    quote = None;
                    i += 1;
                } else {
                    cur.push(ch);
                    i += 1;
                }
            }
            continue;
        }

        if !in_token && commenters.contains(ch) {
            while i < n && chars[i] != '\n' {
                i += 1;
            }
            continue;
        }

        if whitespace.contains(ch) {
            if in_token {
                tokens.push(std::mem::take(&mut cur));
                in_token = false;
            }
            i += 1;
            continue;
        }

        if !punct.is_empty() && punct.contains(ch) {
            if in_token {
                tokens.push(std::mem::take(&mut cur));
                in_token = false;
            }
            let mut ptok = String::new();
            while i < n && punct.contains(chars[i]) {
                ptok.push(chars[i]);
                i += 1;
            }
            tokens.push(ptok);
            continue;
        }

        if ch == '\\' {
            if i + 1 >= n {
                return Err(());
            }
            cur.push(chars[i + 1]);
            in_token = true;
            i += 2;
            continue;
        }

        if ch == '\'' || ch == '"' {
            quote = Some(ch);
            in_token = true;
            i += 1;
            continue;
        }

        cur.push(ch);
        in_token = true;
        i += 1;
    }

    if quote.is_some() {
        return Err(());
    }
    if in_token {
        tokens.push(cur);
    }
    Ok(tokens)
}

fn shlex_split(s: &str) -> Result<Vec<String>, ()> {
    shlex_lex(s, " \t\r\n", "", "")
}

fn shlex_quote(s: &str) -> String {
    if s.is_empty() {
        return "''".to_string();
    }
    let safe = s.bytes().all(|b| {
        b.is_ascii_alphanumeric() || matches!(b, b'_' | b'@' | b'%' | b'+' | b'=' | b':' | b',' | b'.' | b'/' | b'-')
    });
    if safe {
        return s.to_string();
    }
    let mut out = String::with_capacity(s.len() + 2);
    out.push('\'');
    for ch in s.chars() {
        if ch == '\'' {
            out.push_str("'\"'\"'");
        } else {
            out.push(ch);
        }
    }
    out.push('\'');
    out
}

// ============================================================================
// Pattern helpers (zero-dep exact equivalents of router.py regexes)
// ============================================================================

fn is_word_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

fn is_py_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c)
}

fn basename_str(p: &str) -> &str {
    match p.rfind('/') {
        Some(idx) => &p[idx + 1..],
        None => p,
    }
}

fn comma_u64(n: u64) -> String {
    let s = n.to_string();
    let bytes = s.as_bytes();
    let mut out = String::with_capacity(s.len() + s.len() / 3);
    for (i, &b) in bytes.iter().enumerate() {
        if i > 0 && (bytes.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(b as char);
    }
    out
}

/// Exact match for router.py CD_PREFIX:
/// ^\s*cd\s+(?:[A-Za-z0-9_./~@%+:,-]+|\$[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z0-9_./@%+:,-]*)?|'[^'\n]*'|"[^"\n$`\\]*")[ \t]*(?:&&|;|\n)\s*(?=\S)
fn match_cd_prefix(s: &str) -> Option<usize> {
    let b = s.as_bytes();
    let n = b.len();
    let mut i = 0;
    while i < n && is_py_ws(b[i]) {
        i += 1;
    }
    if i + 2 > n || &b[i..i + 2] != b"cd" {
        return None;
    }
    i += 2;
    let ws0 = i;
    while i < n && is_py_ws(b[i]) {
        i += 1;
    }
    if i == ws0 || i >= n {
        return None;
    }

    if b[i] == b'\'' {
        i += 1;
        while i < n && b[i] != b'\'' && b[i] != b'\n' {
            i += 1;
        }
        if i >= n || b[i] != b'\'' {
            return None;
        }
        i += 1;
    } else if b[i] == b'"' {
        i += 1;
        while i < n && !matches!(b[i], b'"' | b'\n' | b'$' | b'`' | b'\\') {
            i += 1;
        }
        if i >= n || b[i] != b'"' {
            return None;
        }
        i += 1;
    } else if b[i] == b'$' {
        i += 1;
        if i >= n || !(b[i].is_ascii_alphabetic() || b[i] == b'_') {
            return None;
        }
        i += 1;
        while i < n && (b[i].is_ascii_alphanumeric() || b[i] == b'_') {
            i += 1;
        }
        if i < n && b[i] == b'/' {
            i += 1;
            while i < n
                && (b[i].is_ascii_alphanumeric()
                    || matches!(b[i], b'_' | b'.' | b'/' | b'@' | b'%' | b'+' | b':' | b',' | b'-'))
            {
                i += 1;
            }
        }
    } else {
        let start = i;
        while i < n
            && (b[i].is_ascii_alphanumeric()
                || matches!(
                    b[i],
                    b'_' | b'.' | b'/' | b'~' | b'@' | b'%' | b'+' | b':' | b',' | b'-'
                ))
        {
            i += 1;
        }
        if i == start {
            return None;
        }
    }

    while i < n && matches!(b[i], b' ' | b'\t') {
        i += 1;
    }
    if i + 2 <= n && &b[i..i + 2] == b"&&" {
        i += 2;
    } else if i < n && (b[i] == b';' || b[i] == b'\n') {
        i += 1;
    } else {
        return None;
    }
    while i < n && is_py_ws(b[i]) {
        i += 1;
    }
    if i < n && !is_py_ws(b[i]) {
        Some(i)
    } else {
        None
    }
}

/// Exact match for router.py SAFE_ENV at position 0 of `s`:
/// (?:TZ|LANG|LC_ALL|CI|NODE_ENV|FORCE_COLOR|NO_COLOR|PYTHONDONTWRITEBYTECODE|PYTHONUNBUFFERED|PYTHONHASHSEED|RUST_BACKTRACE|GOFLAGS|CARGO_TERM_COLOR)=[A-Za-z0-9_./:+,-]*[ \t]+
fn match_safe_env(s: &str) -> Option<usize> {
    const NAMES: &[&str] = &[
        "TZ",
        "LANG",
        "LC_ALL",
        "CI",
        "NODE_ENV",
        "FORCE_COLOR",
        "NO_COLOR",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUNBUFFERED",
        "PYTHONHASHSEED",
        "RUST_BACKTRACE",
        "GOFLAGS",
        "CARGO_TERM_COLOR",
    ];
    let eq = s.find('=')?;
    let name = &s[..eq];
    if !NAMES.contains(&name) {
        return None;
    }
    let b = s.as_bytes();
    let n = b.len();
    let mut i = eq + 1;
    while i < n
        && (b[i].is_ascii_alphanumeric()
            || matches!(b[i], b'_' | b'.' | b'/' | b':' | b'+' | b',' | b'-'))
    {
        i += 1;
    }
    let ws0 = i;
    while i < n && matches!(b[i], b' ' | b'\t') {
        i += 1;
    }
    if i > ws0 {
        Some(i)
    } else {
        None
    }
}

fn strip_trailing_stderr_merge(s: &str) -> &str {
    if let Some(before) = s.strip_suffix("2>&1") {
        let trimmed = before.trim_end_matches(|c| c == ' ' || c == '\t');
        if trimmed.len() < before.len() {
            return trimmed;
        }
    }
    s
}

fn check_split(raw: &str) -> (&'static str, &str, &str, &'static str) {
    let mut opn = "";
    let mut close = "";
    let mut s = raw;
    if s.starts_with('(') && s.ends_with(')') && s.len() >= 2 && match_cd_prefix(&s[1..]).is_some() {
        opn = "(";
        close = ")";
        s = s[1..s.len() - 1].trim();
    }
    let mut i = match_cd_prefix(s).unwrap_or(0);
    while let Some(adv) = match_safe_env(&s[i..]) {
        i += adv;
    }
    let prefix = &s[..i];
    let core = strip_trailing_stderr_merge(&s[i..]);
    (opn, prefix, core, close)
}

fn has_unsafe(s: &str) -> bool {
    let b = s.as_bytes();
    for i in 0..b.len() {
        match b[i] {
            b'|' | b'&' | b';' | b'<' | b'>' | b'(' | b')' | b'`' | b'\n' | b'\r' | b'\\' | b'#' => {
                return true;
            }
            b'$' if i + 1 < b.len() && (b[i + 1] == b'(' || b[i + 1] == b'{') => return true,
            _ => {}
        }
    }
    false
}

fn has_spill_unsafe(s: &str) -> bool {
    let b = s.as_bytes();
    for i in 0..b.len() {
        match b[i] {
            b'`' | b'\r' => return true,
            b'$' if i + 1 < b.len() && (b[i + 1] == b'(' || b[i + 1] == b'{') => return true,
            _ => {}
        }
    }
    false
}

fn is_python_bin(s: &str) -> bool {
    if s == "python" || s == "python3" {
        return true;
    }
    if let Some(rest) = s.strip_prefix("python3.") {
        return !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_digit());
    }
    false
}

fn is_npm_script(name: &str) -> bool {
    let base = name.split(':').next().unwrap_or("");
    matches!(
        base,
        "test" | "verify" | "check" | "lint" | "build" | "typecheck" | "type-check" | "ci"
    )
}

fn strip_pkg_flags<'a>(rest: &'a [String]) -> &'a [String] {
    let mut i = 0;
    while i < rest.len() {
        let a = rest[i].as_str();
        if matches!(a, "--filter" | "-F" | "-C" | "--dir" | "--prefix") && i + 1 < rest.len() {
            i += 2;
        } else if a.starts_with("--filter=")
            || a.starts_with("--dir=")
            || a.starts_with("--prefix=")
            || matches!(a, "-r" | "--recursive" | "--silent" | "-s")
        {
            i += 1;
        } else {
            break;
        }
    }
    &rest[i..]
}

fn is_verbose_check(argv: &[String]) -> bool {
    if argv.is_empty() {
        return false;
    }
    let head = argv[0].as_str();
    let rest = &argv[1..];
    const WRAPPERS: &[&str] = &[
        "quiet-pass",
        "siso-run",
        "rtk",
        "time",
        "timeout",
        "env",
        "sudo",
        "nohup",
        "xargs",
        "watch",
        "exec",
    ];
    const INTERACTIVE: &[&str] = &[
        "--watch",
        "-w",
        "--watchAll",
        "watch",
        "--pdb",
        "--trace",
        "--ui",
        "--inspect",
        "--inspect-brk",
        "--interactive",
        "-i",
        "--serve",
        "dev",
        "serve",
        "start",
    ];
    const SOLO: &[&str] = &[
        "pytest",
        "py.test",
        "tsc",
        "tsgo",
        "oxlint",
        "eslint",
        "vitest",
        "jest",
        "mypy",
        "ruff",
        "pyright",
        "playwright",
    ];
    if head.contains('/') || WRAPPERS.contains(&head) || head.contains('=') {
        return false;
    }
    if rest.iter().any(|a| INTERACTIVE.contains(&a.as_str())) {
        return false;
    }
    if SOLO.contains(&head) {
        if head == "vitest" && rest.first().map(|s| s.as_str()) != Some("run") {
            return false;
        }
        if head == "playwright" && rest.first().map(|s| s.as_str()) != Some("test") {
            return false;
        }
        return true;
    }
    if is_python_bin(head) {
        return rest.len() >= 2
            && rest[0] == "-m"
            && matches!(rest[1].as_str(), "pytest" | "unittest" | "mypy");
    }
    if matches!(head, "node" | "tsx") {
        return rest.iter().any(|a| a == "--test");
    }
    if head == "uv" {
        return rest.len() >= 2 && rest[0] == "run" && is_verbose_check(&rest[1..]);
    }
    if matches!(head, "npm" | "pnpm" | "yarn" | "bun") {
        let sub = strip_pkg_flags(rest);
        if sub.is_empty() {
            return false;
        }
        if sub[0] == "test" {
            return true;
        }
        if sub[0] == "run" && sub.len() >= 2 {
            return is_npm_script(&sub[1]);
        }
        if sub[0] == "exec" && sub.len() >= 2 {
            return is_verbose_check(&sub[1..]);
        }
        if matches!(head, "pnpm" | "yarn" | "bun")
            && (is_npm_script(&sub[0]) || is_verbose_check(sub))
        {
            return true;
        }
        return false;
    }
    if head == "npx" {
        if let Some(first) = rest.first() {
            let f = first.as_str();
            if matches!(
                f,
                "tsc" | "tsgo" | "oxlint" | "eslint" | "jest" | "vitest" | "tsx" | "playwright" | "biome" | "turbo"
            ) {
                return matches!(f, "biome" | "turbo") || is_verbose_check(rest);
            }
        }
        return false;
    }
    if head == "turbo" {
        return rest.len() >= 2 && rest[0] == "run" && is_npm_script(&rest[1]);
    }
    if head == "biome" {
        return rest
            .first()
            .map(|s| matches!(s.as_str(), "check" | "lint" | "ci"))
            .unwrap_or(false);
    }
    if head == "cargo" {
        return rest
            .first()
            .map(|s| matches!(s.as_str(), "test" | "build" | "check" | "clippy"))
            .unwrap_or(false);
    }
    if head == "go" {
        return rest
            .first()
            .map(|s| matches!(s.as_str(), "test" | "build" | "vet"))
            .unwrap_or(false);
    }
    false
}

fn is_runnable(path: &Path) -> bool {
    let meta = match fs::metadata(path) {
        Ok(m) => m,
        Err(_) => return false,
    };
    if !meta.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        (meta.permissions().mode() & 0o111) != 0
    }
    #[cfg(not(unix))]
    {
        true
    }
}

fn find_tool(name: &str, env_map: &HashMap<String, String>, here: &Path, router_fallback: bool) -> Option<String> {
    if let Some(path_var) = env_map.get("PATH") {
        for dir in env::split_paths(path_var) {
            if dir.as_os_str().is_empty() {
                continue;
            }
            let p = dir.join(name);
            if is_runnable(&p) {
                return Some(p.to_string_lossy().into_owned());
            }
        }
    }
    let p = here.join(name);
    if is_runnable(&p) {
        return Some(p.to_string_lossy().into_owned());
    }
    if router_fallback && env_map.get("SISO_DIET_HERE").is_none() && env_map.get("SISO_DIET_SELF").is_none() {
        if let Some(home) = env_map.get("HOME") {
            let local = PathBuf::from(home).join(".local/bin").join(name);
            if is_runnable(&local) {
                return Some(local.to_string_lossy().into_owned());
            }
        }
    }
    None
}

// ============================================================================
// Rule D: Bash advisory hints
// ============================================================================

fn contains_word_ci(haystack: &str, word: &str) -> bool {
    let h = haystack.to_ascii_lowercase();
    let w = word.to_ascii_lowercase();
    let hb = h.as_bytes();
    let wb = w.as_bytes();
    if wb.is_empty() || hb.len() < wb.len() {
        return false;
    }
    let mut start = 0;
    while let Some(pos) = h[start..].find(&w) {
        let abs = start + pos;
        let left_ok = abs == 0 || !is_word_byte(hb[abs - 1]);
        let right_ok = abs + wb.len() == hb.len() || !is_word_byte(hb[abs + wb.len()]);
        if left_ok && right_ok {
            return true;
        }
        start = abs + 1;
    }
    false
}

fn has_loop_sleep(raw_cmd: &str) -> bool {
    let b = raw_cmd.as_bytes();
    let n = b.len();
    let mut loop_end: Option<usize> = None;
    for kw in ["while", "for", "until"] {
        let kb = kw.as_bytes();
        let mut pos = 0;
        while pos + kb.len() <= n {
            if let Some(rel) = raw_cmd[pos..].find(kw) {
                let abs = pos + rel;
                let left_ok = abs == 0 || !is_word_byte(b[abs - 1]);
                let right_ok = abs + kb.len() == n || !is_word_byte(b[abs + kb.len()]);
                if left_ok && right_ok {
                    let end = abs + kb.len();
                    loop_end = Some(match loop_end {
                        Some(prev) => prev.min(end),
                        None => end,
                    });
                    break;
                }
                pos = abs + 1;
            } else {
                break;
            }
        }
    }
    let start = match loop_end {
        Some(s) => s,
        None => return false,
    };
    let mut pos = start;
    while pos + 5 <= n {
        if let Some(rel) = raw_cmd[pos..].find("sleep") {
            let abs = pos + rel;
            let left_ok = abs == 0 || !is_word_byte(b[abs - 1]);
            if left_ok {
                let mut j = abs + 5;
                let ws0 = j;
                while j < n && is_py_ws(b[j]) {
                    j += 1;
                }
                if j > ws0 && j < n && b[j].is_ascii_digit() {
                    return true;
                }
            }
            pos = abs + 1;
        } else {
            break;
        }
    }
    false
}

fn sleep_seconds(argv: &[String], raw_cmd: &str) -> f64 {
    if argv.len() >= 2 && basename_str(&argv[0]) == "sleep" {
        let arg = argv[1].as_str();
        if !arg.is_empty() {
            let last = arg.as_bytes()[arg.len() - 1];
            let (num_str, mult) = match last {
                b's' => (&arg[..arg.len() - 1], 1.0),
                b'm' => (&arg[..arg.len() - 1], 60.0),
                b'h' => (&arg[..arg.len() - 1], 3600.0),
                b'd' => (&arg[..arg.len() - 1], 86400.0),
                _ => (arg, 1.0),
            };
            // Validate \d+(?:\.\d+)?
            if !num_str.is_empty() {
                let valid = if let Some((a, b)) = num_str.split_once('.') {
                    !a.is_empty()
                        && !b.is_empty()
                        && a.bytes().all(|c| c.is_ascii_digit())
                        && b.bytes().all(|c| c.is_ascii_digit())
                } else {
                    num_str.bytes().all(|c| c.is_ascii_digit())
                };
                if valid {
                    if let Ok(v) = num_str.parse::<f64>() {
                        return v * mult;
                    }
                }
            }
        }
    }
    if has_loop_sleep(raw_cmd) {
        return 15.0;
    }
    0.0
}

fn is_recursive_grep(argv: &[String]) -> bool {
    if argv.is_empty() {
        return false;
    }
    if !matches!(basename_str(&argv[0]), "grep" | "egrep" | "fgrep") {
        return false;
    }
    for a in &argv[1..] {
        if a == "--" {
            break;
        }
        if matches!(a.as_str(), "-r" | "-R" | "--recursive" | "--dereference-recursive") {
            return true;
        }
        if a.starts_with('-') && !a.starts_with("--") && (a[1..].contains('r') || a[1..].contains('R')) {
            return true;
        }
    }
    false
}

fn is_local_dev_url(tok: &str) -> bool {
    let lower = tok.to_ascii_lowercase();
    let b = lower.as_bytes();
    let mut start = 0;
    while let Some(rel) = lower[start..].find("http") {
        let abs = start + rel;
        let rest = &lower[abs..];
        let after_scheme = if let Some(r) = rest.strip_prefix("http://") {
            r
        } else if let Some(r) = rest.strip_prefix("https://") {
            r
        } else {
            start = abs + 4;
            continue;
        };
        if let Some(after_host) = match_local_dev_host(after_scheme) {
            if after_host.is_empty() || after_host.starts_with(':') || after_host.starts_with('/') {
                return true;
            }
        }
        let _ = b;
        start = abs + 4;
    }
    false
}

fn match_local_dev_host(s: &str) -> Option<&str> {
    if let Some(r) = s.strip_prefix("localhost") {
        return Some(r);
    }
    if let Some(r) = s.strip_prefix("[::1]") {
        return Some(r);
    }
    if let Some(r) = s.strip_prefix("127.") {
        // 3 dot-separated 1-3 digit octets
        let b = r.as_bytes();
        let mut i = 0;
        for oct in 0..3 {
            let d0 = i;
            while i < b.len() && b[i].is_ascii_digit() && i - d0 < 3 {
                i += 1;
            }
            if i == d0 {
                return None;
            }
            if oct < 2 {
                if i >= b.len() || b[i] != b'.' {
                    return None;
                }
                i += 1;
            }
        }
        return Some(&r[i..]);
    }
    if s.starts_with("dev.") || s.starts_with("dev-") {
        let b = s.as_bytes();
        let mut i = 4;
        while i < b.len() && (b[i].is_ascii_alphanumeric() || b[i] == b'.' || b[i] == b'-') {
            i += 1;
        }
        if i > 4 {
            return Some(&s[i..]);
        }
    }
    None
}

fn has_openapi_path(tok: &str) -> bool {
    let lower = tok.to_ascii_lowercase();
    for needle in ["/openapi.json", "/openapi.yaml", "/openapi.yml", "/swagger.json", "/swagger/", "/api-docs/"] {
        if lower.contains(needle) {
            return true;
        }
    }
    lower.ends_with("/swagger") || lower.ends_with("/api-docs")
}

fn advise_bash(argv: &[String], raw_cmd: &str) -> Json {
    if argv.is_empty() {
        return empty_obj();
    }
    if sleep_seconds(argv, raw_cmd) >= 15.0 {
        return hint(
            "siso-diet: shell sleep polling burns wall time and risks 5m prompt-cache TTL expiry (siso how 67) — prefer reactive wakeup (t3_background_wait / schedule) or event-driven wait commands.",
        );
    }
    if is_recursive_grep(argv) {
        return hint(
            "siso-diet: recursive grep scans ignored/large trees slowly — prefer `rg` (respects .gitignore, ~10x faster) or `siso-codegraph find <symbol>`.",
        );
    }
    let head = basename_str(&argv[0]);
    let rest = &argv[1..];
    if matches!(head, "curl" | "wget") {
        let local_urls: Vec<&String> = rest.iter().filter(|tok| is_local_dev_url(tok)).collect();
        const CURL_MUTATE: &[&str] = &[
            "-X",
            "--request",
            "-d",
            "--data",
            "--data-raw",
            "--data-binary",
            "--data-urlencode",
            "-F",
            "--form",
            "-T",
            "--upload-file",
            "-o",
            "--output",
            "-O",
            "--remote-name",
        ];
        let mutates = rest.iter().any(|a| {
            CURL_MUTATE.contains(&a.as_str())
                || a.starts_with("-X")
                || a.starts_with("-d")
                || a.starts_with("-o")
                || a.starts_with("--data=")
                || a.starts_with("--output=")
        });
        if !local_urls.is_empty() && !mutates {
            if local_urls.iter().any(|tok| has_openapi_path(tok)) {
                return hint(
                    "siso-diet: probing a local/DEV OpenAPI spec — prefer `siso-api-fuzz fuzz-single <spec> <origin> --stateful` (or `siso-ui api-get`) for $0 contract & 5xx fuzzing over raw curl.",
                );
            }
            return hint(
                "siso-diet: probing a local/DEV surface — prefer `siso-ui api-get <path> --url <origin>` or `siso-ui smoke --url <url>` (compact output, LIVE-fenced) over raw curl.",
            );
        }
    }
    if matches!(head, "node" | "tsx" | "bun" | "python" | "python3")
        && rest.iter().any(|a| matches!(a.as_str(), "-e" | "--eval" | "-c"))
        && (contains_word_ci(raw_cmd, "playwright") || contains_word_ci(raw_cmd, "puppeteer"))
    {
        return hint(
            "siso-diet: ad-hoc browser script — prefer `siso-ui snapshot --driver agent-browser --url <url>` (compact @e refs), `siso-ui smoke --url <url>` ($0 DOM/overflow/a11y check), or `siso-ui-fuzz bombadil <url>`.",
        );
    }
    empty_obj()
}

fn split_first_seg(core: &str) -> &str {
    let b = core.as_bytes();
    for i in 0..b.len() {
        if matches!(b[i], b'|' | b';' | b'\n') {
            return core[..i].trim();
        }
        if b[i] == b'&' && i + 1 < b.len() && b[i + 1] == b'&' {
            return core[..i].trim();
        }
    }
    core.trim()
}

// ============================================================================
// Rule C: Read-only siso-spill rewrite
// ============================================================================

fn parse_sed_addr(b: &[u8], i: usize) -> Option<usize> {
    if i >= b.len() {
        return None;
    }
    if b[i] == b'$' {
        return Some(i + 1);
    }
    if b[i].is_ascii_digit() {
        let mut j = i + 1;
        while j < b.len() && b[j].is_ascii_digit() {
            j += 1;
        }
        return Some(j);
    }
    if b[i] == b'/' {
        let mut j = i + 1;
        while j < b.len() && b[j] != b'/' && b[j] != b'\n' {
            j += 1;
        }
        if j < b.len() && b[j] == b'/' {
            return Some(j + 1);
        }
    }
    None
}

/// Exact match for router.py SED_SCRIPT:
/// ^\s*(?:ADDR(?:\s*,\s*(?:ADDR|\+\d+))?\s*p|\d+\s*q)\s*$
fn sed_script_part_ok(part: &str) -> bool {
    let b = part.as_bytes();
    let n = b.len();
    let mut i = 0;
    while i < n && is_py_ws(b[i]) {
        i += 1;
    }
    // Try \d+\s*q
    if i < n && b[i].is_ascii_digit() {
        let mut j = i;
        while j < n && b[j].is_ascii_digit() {
            j += 1;
        }
        while j < n && is_py_ws(b[j]) {
            j += 1;
        }
        if j < n && b[j] == b'q' {
            let mut k = j + 1;
            while k < n && is_py_ws(b[k]) {
                k += 1;
            }
            if k == n {
                return true;
            }
        }
    }
    // Try ADDR(?:\s*,\s*(?:ADDR|\+\d+))?\s*p
    let mut j = match parse_sed_addr(b, i) {
        Some(next) => next,
        None => return false,
    };
    let save = j;
    while j < n && is_py_ws(b[j]) {
        j += 1;
    }
    if j < n && b[j] == b',' {
        j += 1;
        while j < n && is_py_ws(b[j]) {
            j += 1;
        }
        if j < n && b[j] == b'+' {
            j += 1;
            let d0 = j;
            while j < n && b[j].is_ascii_digit() {
                j += 1;
            }
            if j == d0 {
                return false;
            }
        } else {
            j = match parse_sed_addr(b, j) {
                Some(next) => next,
                None => return false,
            };
        }
    } else {
        j = save;
    }
    while j < n && is_py_ws(b[j]) {
        j += 1;
    }
    if j >= n || b[j] != b'p' {
        return false;
    }
    j += 1;
    while j < n && is_py_ws(b[j]) {
        j += 1;
    }
    j == n
}

fn sed_read_only(rest: &[String]) -> bool {
    let mut scripts: Vec<&str> = Vec::new();
    let mut files: Vec<&str> = Vec::new();
    let mut i = 0;
    while i < rest.len() {
        let a = rest[i].as_str();
        if a == "-e" {
            if i + 1 >= rest.len() {
                return false;
            }
            scripts.push(rest[i + 1].as_str());
            i += 2;
            continue;
        }
        if matches!(a, "--quiet" | "--silent" | "--posix" | "--regexp-extended") {
            // ok
        } else if a.starts_with('-') && a.len() > 1 {
            if !a[1..].bytes().all(|b| matches!(b, b'n' | b'E' | b'r' | b's' | b'u')) {
                return false;
            }
        } else if scripts.is_empty() && files.is_empty() {
            scripts.push(a);
        } else {
            files.push(a);
        }
        i += 1;
    }
    !scripts.is_empty() && scripts.iter().all(|s| s.split(';').all(sed_script_part_ok))
}

fn git_read_only(rest: &[String]) -> Option<String> {
    let mut i = 0;
    while i < rest.len() && rest[i].starts_with('-') {
        if rest[i] == "-C" && i + 1 < rest.len() {
            i += 2;
        } else if rest[i] == "--no-pager" {
            i += 1;
        } else {
            return None;
        }
    }
    if i >= rest.len() {
        return None;
    }
    let sub = rest[i].as_str();
    if !matches!(
        sub,
        "show" | "log" | "diff" | "status" | "blame" | "ls-files" | "ls-tree" | "grep"
    ) {
        return None;
    }
    for a in &rest[i + 1..] {
        if a.starts_with("--output")
            || a.starts_with("--open-files-in-pager")
            || (sub == "grep" && a.starts_with("-O"))
        {
            return None;
        }
    }
    Some(format!("git-{}", sub))
}

fn spill_lines(s: &str) -> Option<String> {
    let chars: Vec<char> = s.chars().collect();
    let n = chars.len();
    let mut out = String::with_capacity(s.len());
    let mut q: Option<char> = None;
    let mut i = 0;
    let mut word_start = true;
    while i < n {
        let ch = chars[i];
        if q == Some('\'') {
            out.push(ch);
            if ch == '\'' {
                q = None;
            }
            i += 1;
            continue;
        }
        if q == Some('"') {
            if ch == '\\' && i + 1 < n {
                out.push(ch);
                out.push(chars[i + 1]);
                i += 2;
                continue;
            }
            out.push(ch);
            if ch == '"' {
                q = None;
            }
            i += 1;
            continue;
        }
        if ch == '\\' {
            if i + 1 >= n || chars[i + 1] == '\n' {
                return None;
            }
            out.push(ch);
            out.push(chars[i + 1]);
            i += 2;
            word_start = false;
            continue;
        }
        if ch == '\'' || ch == '"' {
            q = Some(ch);
        } else if ch == '\n' {
            out.push_str(" ; ");
            i += 1;
            word_start = true;
            continue;
        } else if ch == '#' && word_start {
            while i < n && chars[i] != '\n' {
                i += 1;
            }
            continue;
        }
        word_start = matches!(ch, ' ' | '\t' | ';' | '|' | '&');
        out.push(ch);
        i += 1;
    }
    if q.is_some() {
        None
    } else {
        Some(out)
    }
}

fn spill_label(argv: &[String]) -> Option<String> {
    if argv.is_empty() {
        return None;
    }
    let head = argv[0].as_str();
    let rest = &argv[1..];
    if head.contains('/') || head.contains('=') {
        return None;
    }
    const SIMPLE: &[&str] = &[
        "cat", "head", "nl", "wc", "ls", "rg", "grep", "egrep", "fgrep", "jq", "diff", "cut",
        "echo", "pwd", "stat", "true",
    ];
    if SIMPLE.contains(&head) {
        if head == "rg" && rest.iter().any(|a| a.starts_with("--pre")) {
            return None;
        }
        return Some(head.to_string());
    }
    if head == "tail" {
        for a in rest {
            if a.starts_with("--follow")
                || a == "--retry"
                || (a.starts_with('-') && !a.starts_with("--") && (a[1..].contains('f') || a[1..].contains('F')))
            {
                return None;
            }
        }
        return Some("tail".to_string());
    }
    if head == "tree" {
        if rest.iter().any(|a| a.starts_with("-o")) {
            return None;
        }
        return Some("tree".to_string());
    }
    if head == "find" {
        const FIND_BAD: &[&str] = &[
            "-delete",
            "-exec",
            "-execdir",
            "-ok",
            "-okdir",
            "-fprint",
            "-fprint0",
            "-fprintf",
            "-fls",
        ];
        if rest.iter().any(|a| FIND_BAD.contains(&a.as_str())) {
            return None;
        }
        return Some("find".to_string());
    }
    if head == "sed" {
        return if sed_read_only(rest) {
            Some("sed".to_string())
        } else {
            None
        };
    }
    if head == "git" {
        return git_read_only(rest);
    }
    if head == "date" {
        let ok = rest.iter().all(|a| {
            (a.starts_with('+') || a.starts_with('-'))
                && !(a.starts_with("-s")
                    || a.starts_with("--set")
                    || a.starts_with("-f")
                    || a.starts_with("--file"))
        });
        return if ok { Some("date".to_string()) } else { None };
    }
    if head == "command" {
        return if matches!(rest.first().map(|s| s.as_str()), Some("-v" | "-V")) {
            Some("command".to_string())
        } else {
            None
        };
    }
    None
}

fn spill_split(cmd: &str) -> (&str, &str) {
    let s = cmd.trim();
    if let Some(end) = match_cd_prefix(s) {
        (&s[..end], &s[end..])
    } else {
        ("", s)
    }
}

fn spill_target(cmd: &str) -> Option<String> {
    let (_prefix, body) = spill_split(cmd);
    if body.is_empty() || cmd.contains(RAW_MARKER) || has_spill_unsafe(cmd) {
        return None;
    }
    let normalized = spill_lines(body)?;
    let toks = shlex_lex(&normalized, " \t\r\n", "();<>|&", "").ok()?;
    let mut segs: Vec<Vec<String>> = Vec::new();
    let mut cur: Vec<String> = Vec::new();
    let mut i = 0;
    while i < toks.len() {
        let t = toks[i].as_str();
        if matches!(t, "|" | "||" | "&&" | ";") {
            segs.push(std::mem::take(&mut cur));
        } else if !t.is_empty() && t.bytes().all(|b| matches!(b, b'(' | b')' | b';' | b'<' | b'>' | b'|' | b'&')) {
            let nxt = toks.get(i + 1).map(|s| s.as_str());
            if cur.last().map(|s| s.as_str()) == Some("2")
                && matches!((t, nxt), (">", Some("/dev/null")) | (">&", Some("1")))
            {
                cur.pop();
                i += 2;
                continue;
            }
            return None;
        } else {
            cur.push(toks[i].clone());
        }
        i += 1;
    }
    segs.push(cur);
    let non_empty: Vec<Vec<String>> = segs.into_iter().filter(|s| !s.is_empty()).collect();
    if non_empty.is_empty() {
        return None;
    }
    let mut labels: Vec<String> = Vec::with_capacity(non_empty.len());
    for seg in &non_empty {
        labels.push(spill_label(seg)?);
    }
    const FILLER: &[&str] = &["echo", "pwd", "true", "date", "command"];
    if let Some(real) = labels.iter().find(|l| !FILLER.contains(&l.as_str())) {
        Some(real.clone())
    } else {
        labels.into_iter().next()
    }
}

fn spill_bash(
    tool_input: &BTreeMap<String, Json>,
    stripped: &str,
    env_map: &HashMap<String, String>,
    here: &Path,
    router_fallback: bool,
) -> Json {
    if env_map.get("SISO_DIET_SPILL").map(|s| s.as_str()) == Some("0") {
        return empty_obj();
    }
    if tool_input.get("run_in_background").map(|v| v.is_truthy()).unwrap_or(false) {
        return empty_obj();
    }
    let label = match spill_target(stripped) {
        Some(l) => l,
        None => return empty_obj(),
    };
    let sp = match find_tool("siso-spill", env_map, here, router_fallback) {
        Some(p) => p,
        None => return empty_obj(),
    };
    let (prefix, body) = spill_split(stripped);
    let mut new_input = tool_input.clone();
    new_input.insert(
        "command".to_string(),
        Json::Str(format!(
            "{}{} run --label {} --sh {}",
            prefix,
            shlex_quote(&sp),
            label,
            shlex_quote(body)
        )),
    );
    let mut inner = BTreeMap::new();
    inner.insert("hookEventName".to_string(), Json::Str(EVENT.to_string()));
    inner.insert("permissionDecision".to_string(), Json::Str("allow".to_string()));
    inner.insert(
        "permissionDecisionReason".to_string(),
        Json::Str(
            "siso-diet: read-only output capped by siso-spill; the handle line fetches the rest (SISO_DIET_RAW=1 for raw)"
                .to_string(),
        ),
    );
    inner.insert("updatedInput".to_string(), Json::Obj(new_input));
    let mut outer = BTreeMap::new();
    outer.insert("hookSpecificOutput".to_string(), Json::Obj(inner));
    Json::Obj(outer)
}

fn rewrite_bash(
    tool_input: &BTreeMap<String, Json>,
    env_map: &HashMap<String, String>,
    here: &Path,
    router_fallback: bool,
) -> Json {
    let cmd = match tool_input.get("command").and_then(|v| v.as_str()) {
        Some(c) => c,
        None => return empty_obj(),
    };
    let stripped = cmd.trim();
    if stripped.is_empty() || stripped.contains(RAW_MARKER) {
        return empty_obj();
    }
    let (opn, prefix, core, close) = check_split(stripped);
    if has_unsafe(core) {
        let spilled = spill_bash(tool_input, stripped, env_map, here, router_fallback);
        if spilled.as_obj().map(|m| !m.is_empty()).unwrap_or(false) {
            return spilled;
        }
        let first_seg = split_first_seg(core);
        return match shlex_split(first_seg) {
            Ok(argv) => advise_bash(&argv, stripped),
            Err(_) => empty_obj(),
        };
    }
    let argv = match shlex_split(core) {
        Ok(a) => a,
        Err(_) => return empty_obj(),
    };
    if argv.len() >= 3
        && argv[0] == "gh"
        && argv[1] == "pr"
        && argv[2] == "view"
        && (prefix.is_empty() || prefix.trim_end().ends_with("&&"))
    {
        return hint(
            "siso-diet: prefer `factory pr <owner/repo#N>` over `gh pr view` for compact PR status + CI summary.",
        );
    }
    if !is_verbose_check(&argv) {
        let mut spilled = spill_bash(tool_input, stripped, env_map, here, router_fallback);
        let adv = advise_bash(&argv, stripped);
        let spilled_non_empty = spilled.as_obj().map(|m| !m.is_empty()).unwrap_or(false);
        let adv_non_empty = adv.as_obj().map(|m| !m.is_empty()).unwrap_or(false);
        if spilled_non_empty && adv_non_empty {
            if let Some(ctx) = adv
                .get("hookSpecificOutput")
                .and_then(|h| h.get("additionalContext"))
                .cloned()
            {
                if let Some(hs) = spilled
                    .as_obj_mut()
                    .and_then(|m| m.get_mut("hookSpecificOutput"))
                    .and_then(|h| h.as_obj_mut())
                {
                    hs.insert("additionalContext".to_string(), ctx);
                }
            }
            return spilled;
        }
        return if spilled_non_empty { spilled } else { adv };
    }
    let qp = match find_tool("quiet-pass", env_map, here, router_fallback) {
        Some(p) => p,
        None => return empty_obj(),
    };
    let mut new_input = tool_input.clone();
    new_input.insert(
        "command".to_string(),
        Json::Str(format!("{}{}{} -- {}{}", opn, prefix, shlex_quote(&qp), core, close)),
    );
    let mut inner = BTreeMap::new();
    inner.insert("hookEventName".to_string(), Json::Str(EVENT.to_string()));
    inner.insert("permissionDecision".to_string(), Json::Str("allow".to_string()));
    inner.insert(
        "permissionDecisionReason".to_string(),
        Json::Str("siso-diet: verbose check routed through quiet-pass (SISO_DIET_RAW=1 for raw)".to_string()),
    );
    inner.insert("updatedInput".to_string(), Json::Obj(new_input));
    let mut outer = BTreeMap::new();
    outer.insert("hookSpecificOutput".to_string(), Json::Obj(inner));
    Json::Obj(outer)
}

// ============================================================================
// Rule B: Read advisor & Rule D: Grep advisor
// ============================================================================

fn is_secret_path(path: &str) -> bool {
    let lower = path.to_ascii_lowercase();
    if lower.contains("secret")
        || lower.contains("credential")
        || lower.contains("token")
        || lower.contains("passw")
    {
        return true;
    }
    for ext in [".pem", ".key", ".p12", ".pfx", ".keystore"] {
        if lower.ends_with(ext) {
            return true;
        }
    }
    for seg in lower.split('/') {
        if seg.starts_with(".env")
            || matches!(seg, ".credentials" | ".ssh" | ".gnupg" | ".aws" | "secret" | "secrets" | "credential" | "credentials")
        {
            return true;
        }
        if let Some(rest) = seg.strip_prefix("id_") {
            if !rest.is_empty() && rest.bytes().all(|b| b.is_ascii_alphanumeric()) {
                return true;
            }
        }
    }
    false
}

/// Exact match for Python os.path.splitext(path)[1].lower()
fn file_ext_lower(path: &str) -> String {
    let base = basename_str(path);
    let bytes = base.as_bytes();
    // Skip leading dots (e.g. ".env" has no extension in Python splitext)
    let mut first_non_dot = 0;
    while first_non_dot < bytes.len() && bytes[first_non_dot] == b'.' {
        first_non_dot += 1;
    }
    if let Some(rel) = base[first_non_dot..].rfind('.') {
        base[first_non_dot + rel..].to_ascii_lowercase()
    } else {
        String::new()
    }
}

fn is_code_ext(ext: &str) -> bool {
    matches!(
        ext,
        ".py" | ".ts" | ".tsx" | ".js" | ".jsx" | ".mjs" | ".cjs" | ".mts" | ".cts" | ".go"
            | ".rs" | ".java" | ".kt" | ".swift" | ".rb" | ".php" | ".c" | ".h" | ".cc" | ".cpp"
            | ".hpp" | ".cs" | ".scala" | ".lua" | ".sh" | ".vue" | ".svelte" | ".sql" | ".dart"
            | ".m" | ".mm" | ".ex" | ".exs" | ".zig"
    )
}

fn skip_spaces_tabs(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && (b[i] == b' ' || b[i] == b'\t') {
        i += 1;
    }
    i
}

fn match_kw_ws<'a>(b: &'a [u8], i: usize, kw: &[u8]) -> Option<usize> {
    if b[i..].starts_with(kw) {
        let j = i + kw.len();
        let k = skip_spaces_tabs(b, j);
        if k > j {
            return Some(k);
        }
    }
    None
}

/// Matches router.py SIG regex on one line (without trailing \n), returning end index in `line`.
fn match_sig_line(line: &[u8]) -> Option<(usize, usize)> {
    let n = line.len();
    let start = skip_spaces_tabs(line, 0);
    let mut i = start;

    // Optional: export[ \t]+(?:default[ \t]+)?
    if let Some(after_exp) = match_kw_ws(line, i, b"export") {
        i = after_exp;
        if let Some(after_def) = match_kw_ws(line, i, b"default") {
            i = after_def;
        }
    }

    // Zero or more: public|private|static|abstract|pub(?:\([^)]*\))? + [ \t]+
    loop {
        if let Some(next) = match_kw_ws(line, i, b"public")
            .or_else(|| match_kw_ws(line, i, b"private"))
            .or_else(|| match_kw_ws(line, i, b"static"))
            .or_else(|| match_kw_ws(line, i, b"abstract"))
        {
            i = next;
            continue;
        }
        if line[i..].starts_with(b"pub") {
            let mut j = i + 3;
            if j < n && line[j] == b'(' {
                j += 1;
                while j < n && line[j] != b')' {
                    j += 1;
                }
                if j < n && line[j] == b')' {
                    j += 1;
                } else {
                    break;
                }
            }
            let k = skip_spaces_tabs(line, j);
            if k > j {
                i = k;
                continue;
            }
        }
        break;
    }

    // Optional: async[ \t]+
    if let Some(after_async) = match_kw_ws(line, i, b"async") {
        i = after_async;
    }

    // Required keyword + [ \t]+
    const KWS: &[&[u8]] = &[
        b"def",
        b"class",
        b"function*",
        b"function",
        b"func",
        b"fn",
        b"interface",
        b"struct",
        b"enum",
        b"trait",
        b"impl",
        b"type",
    ];
    let mut matched_kw = None;
    for &kw in KWS {
        if let Some(next) = match_kw_ws(line, i, kw) {
            matched_kw = Some(next);
            break;
        }
    }
    i = matched_kw?;

    // Required identifier: [A-Za-z_$][\w$]*
    if i >= n || !(line[i].is_ascii_alphabetic() || line[i] == b'_' || line[i] == b'$') {
        return None;
    }
    i += 1;
    while i < n && (line[i].is_ascii_alphanumeric() || line[i] == b'_' || line[i] == b'$') {
        i += 1;
    }
    Some((start, i))
}

fn extract_signatures(data: &[u8], limit: usize) -> Vec<String> {
    let mut out = Vec::new();
    let mut line_no = 1usize;
    let mut pos = 0usize;
    while pos <= data.len() && out.len() < limit {
        let end = match data[pos..].iter().position(|&b| b == b'\n') {
            Some(rel) => pos + rel,
            None => data.len(),
        };
        let line = &data[pos..end];
        if let Some((s, e)) = match_sig_line(line) {
            let text = String::from_utf8_lossy(&line[s..e]);
            let trimmed: String = text.trim().chars().take(100).collect();
            out.push(format!("L{}: {}", line_no, trimmed));
        }
        if end == data.len() {
            break;
        }
        pos = end + 1;
        line_no += 1;
    }
    out
}

fn advise_read(tool_input: &BTreeMap<String, Json>) -> Json {
    let path = match tool_input.get("file_path").and_then(|v| v.as_str()) {
        Some(p) if !p.is_empty() => p,
        _ => return empty_obj(),
    };
    if matches!(tool_input.get("offset"), Some(v) if !matches!(v, Json::Null)) {
        return empty_obj();
    }
    if matches!(tool_input.get("limit"), Some(v) if !matches!(v, Json::Null)) {
        return empty_obj();
    }
    if is_secret_path(path) {
        return empty_obj();
    }
    let ext = file_ext_lower(path);
    if !is_code_ext(&ext) {
        return empty_obj();
    }
    let meta = match fs::metadata(path) {
        Ok(m) => m,
        Err(_) => return empty_obj(),
    };
    if !meta.is_file() || meta.len() == 0 {
        return empty_obj();
    }
    let size = meta.len();
    let mut lines: Option<usize> = None;
    let mut sigs: Vec<String> = Vec::new();
    if size <= COUNT_BYTES {
        let data = match fs::read(path) {
            Ok(d) => d,
            Err(_) => return empty_obj(),
        };
        let lcount = data.iter().filter(|&&b| b == b'\n').count()
            + if data.ends_with(b"\n") { 0 } else { 1 };
        if lcount <= MAX_LINES && size <= MAX_BYTES {
            return empty_obj();
        }
        lines = Some(lcount);
        if size <= SIG_BYTES {
            sigs = extract_signatures(&data, 8);
        }
    }
    let name = basename_str(path);
    let est_tok = size / 4;
    let head = match lines {
        Some(l) => format!("{} lines", l),
        None => "over 8 MB".to_string(),
    };
    let mut msg = format!(
        "siso-diet: {} is {}, {} KB (~{} tokens) and you are reading all of it. Unless you need the whole file, read a slice: Read with offset+limit, or codegraph_slice / codegraph_find for one symbol. A whole read stays in context and is re-sent every turn.",
        name,
        head,
        size / 1024,
        comma_u64(est_tok)
    );
    if !sigs.is_empty() {
        msg.push_str("\nFirst signatures: ");
        msg.push_str(&sigs.join("; "));
    }
    hint(&msg)
}

fn is_identifier(s: &str) -> bool {
    let b = s.as_bytes();
    if b.len() < 4 || b.len() > 61 {
        return false;
    }
    if !(b[0].is_ascii_alphabetic() || b[0] == b'_' || b[0] == b'$') {
        return false;
    }
    b[1..].iter().all(|&c| c.is_ascii_alphanumeric() || c == b'_' || c == b'$')
}

fn advise_grep(tool_input: &BTreeMap<String, Json>) -> Json {
    const COMMON: &[&str] = &[
        "todo", "fixme", "note", "error", "warning", "true", "false", "null", "none", "test",
        "main", "name", "type", "path", "file", "line", "data", "json", "text", "http", "https",
    ];
    let pat = match tool_input.get("pattern").and_then(|v| v.as_str()) {
        Some(p) if is_identifier(p) => p,
        _ => return empty_obj(),
    };
    if COMMON.contains(&pat.to_ascii_lowercase().as_str()) {
        return empty_obj();
    }
    let path = match tool_input.get("path") {
        None => "",
        Some(Json::Str(s)) => s.as_str(),
        Some(_) => return empty_obj(),
    };
    if is_secret_path(path) {
        return empty_obj();
    }
    hint(&format!(
        "siso-diet: symbol lookup for '{}' — prefer siso-codegraph find {} (or codegraph_find / codegraph_slice) to get exact definitions/callers with far fewer tokens.",
        pat, pat
    ))
}

// ============================================================================
// Rule E: GitHub repository creation governance guard
// ============================================================================

fn find_repo_homes(env_map: &HashMap<String, String>, here: &Path) -> Option<PathBuf> {
    if let Some(p) = env_map.get("SISO_REPO_HOMES") {
        let pb = PathBuf::from(p);
        if pb.is_file() {
            return Some(pb);
        }
    }
    let rel = here.join("../steps/repo-map/repo-homes.tsv");
    if rel.is_file() {
        return Some(rel);
    }
    if let Some(home) = env_map.get("HOME") {
        let h = PathBuf::from(home);
        for cand in [
            h.join("Projects/siso-os/steps/repo-map/repo-homes.tsv"),
            h.join("Projects/siso-omarchy/steps/repo-map/repo-homes.tsv"),
            h.join(".local/share/siso-os-live/steps/repo-map/repo-homes.tsv"),
        ] {
            if cand.is_file() {
                return Some(cand);
            }
        }
    }
    None
}

fn unquote_tsv_cell(cell: &str) -> String {
    if cell.len() >= 2 && cell.starts_with('"') && cell.ends_with('"') {
        cell[1..cell.len() - 1].replace("\"\"", "\"")
    } else {
        cell.to_string()
    }
}

fn registered(target: &str, env_map: &HashMap<String, String>, here: &Path) -> bool {
    if target.is_empty() || !target.contains('/') {
        return false;
    }
    let path = match find_repo_homes(env_map, here) {
        Some(p) => p,
        None => return false,
    };
    let text = match fs::read_to_string(path) {
        Ok(t) => t,
        Err(_) => return false,
    };
    let mut lines = text.lines();
    let header = match lines.next() {
        Some(h) => h,
        None => return false,
    };
    let cols: Vec<&str> = header.split('\t').collect();
    let org_idx = match cols.iter().position(|&c| c == "org") {
        Some(i) => i,
        None => return false,
    };
    let repo_idx = match cols.iter().position(|&c| c == "repo") {
        Some(i) => i,
        None => return false,
    };
    let want = target.to_lowercase();
    for line in lines {
        if line.is_empty() {
            continue;
        }
        let fields: Vec<&str> = line.split('\t').collect();
        if org_idx < fields.len() && repo_idx < fields.len() {
            let org = unquote_tsv_cell(fields[org_idx]);
            let repo = unquote_tsv_cell(fields[repo_idx]);
            if format!("{}/{}", org, repo).to_lowercase() == want {
                return true;
            }
        }
    }
    false
}

fn create_target(args: &[String]) -> String {
    let mut i = 0;
    while i < args.len() {
        let a = args[i].as_str();
        if matches!(
            a,
            "-d" | "--description"
                | "-g"
                | "--gitignore"
                | "-h"
                | "--homepage"
                | "-l"
                | "--license"
                | "-r"
                | "--remote"
                | "-s"
                | "--source"
                | "-t"
                | "--team"
                | "-p"
                | "--template"
        ) {
            i += 2;
        } else if !a.starts_with('-') {
            return a.to_string();
        } else {
            i += 1;
        }
    }
    String::new()
}

fn strip_api_field_prefix(arg: &str) -> &str {
    let rest = if let Some(r) = arg.strip_prefix("-f").or_else(|| arg.strip_prefix("-F")) {
        r
    } else if let Some(r) = arg.strip_prefix("--") {
        if let Some(eq) = r.find('=') {
            &r[eq + 1..]
        } else {
            return arg;
        }
    } else {
        return arg;
    };
    rest.strip_prefix('=').unwrap_or(rest)
}

fn api_creation(args: &[String]) -> Option<String> {
    let mut method: Option<String> = None;
    let mut endpoint: Option<String> = None;
    let mut name: Option<String> = None;
    let mut body_file = false;
    let mut implicit_post = false;
    let mut i = 0;
    while i < args.len() {
        let arg = args[i].as_str();
        if matches!(arg, "-X" | "--method") {
            method = Some(args.get(i + 1).cloned().unwrap_or_default());
            i += 2;
            continue;
        }
        if let Some(r) = arg.strip_prefix("-X") {
            method = Some(r.trim_start_matches('=').to_string());
            i += 1;
            continue;
        }
        if let Some(r) = arg.strip_prefix("--method=") {
            method = Some(r.trim_start_matches('=').to_string());
            i += 1;
            continue;
        }
        if matches!(arg, "-f" | "-F" | "--field" | "--raw-field" | "--input") {
            implicit_post = true;
            if arg == "--input" {
                body_file = true;
            }
            let field = args.get(i + 1).map(|s| s.as_str()).unwrap_or("");
            if let Some(n) = field.strip_prefix("name=") {
                name = Some(n.to_string());
            }
            i += 2;
            continue;
        }
        if arg.starts_with("-f")
            || arg.starts_with("-F")
            || arg.starts_with("--field=")
            || arg.starts_with("--raw-field=")
            || arg.starts_with("--input=")
        {
            implicit_post = true;
            if arg.starts_with("--input=") {
                body_file = true;
            }
            let field = strip_api_field_prefix(arg);
            if let Some(n) = field.strip_prefix("name=") {
                name = Some(n.to_string());
            }
            i += 1;
            continue;
        }
        if matches!(
            arg,
            "-H" | "--header" | "--hostname" | "--jq" | "-q" | "-t" | "--template" | "--cache"
        ) {
            i += 2;
            continue;
        }
        if !arg.starts_with('-') && endpoint.is_none() {
            endpoint = Some(arg.to_string());
        }
        i += 1;
    }

    let eff_method = method
        .as_deref()
        .unwrap_or(if implicit_post { "POST" } else { "GET" })
        .to_ascii_uppercase();
    if eff_method != "POST" {
        return None;
    }
    let ep_raw = endpoint.as_deref().unwrap_or("");
    let ep_path = ep_raw.split('?').next().unwrap_or("");
    let ep = ep_path.strip_prefix('/').unwrap_or(ep_path);
    let ep = ep.strip_suffix('/').unwrap_or(ep);
    if ep == "user/repos" {
        return Some(String::new());
    }
    if let Some(rest) = ep.strip_prefix("orgs/") {
        if let Some(org) = rest.strip_suffix("/repos") {
            if !org.is_empty() && !org.contains('/') {
                if let Some(nm) = name {
                    if !nm.is_empty() && !body_file {
                        return Some(format!("{}/{}", org, nm));
                    }
                }
                return Some(String::new());
            }
        }
    }
    None
}

fn is_valid_override_reason(reason: &str) -> bool {
    let b = reason.as_bytes();
    if b.len() < 2 || b[0] != b'R' || !matches!(b[1], b'1'..=b'5') {
        return false;
    }
    if b.len() == 2 {
        return true;
    }
    if reason.contains('\n') {
        return false;
    }
    let mut i = 2;
    let sep0 = i;
    while i < b.len() && matches!(b[i], b' ' | b':' | b'_' | b'-') {
        i += 1;
    }
    i > sep0 && i < b.len() && !is_py_ws(b[i])
}

fn is_env_assignment_prefix(s: &str) -> bool {
    if let Some(eq) = s.find('=') {
        eq > 0 && s[..eq].bytes().all(is_word_byte)
    } else {
        false
    }
}

fn repo_guard(command: Option<&str>, env_map: &HashMap<String, String>, here: &Path) -> Json {
    let cmd = match command {
        Some(c) if c.contains("gh") => c,
        _ => return empty_obj(),
    };
    let mut toks = match shlex_lex(cmd, " \t\r", ";&|()\n", "#") {
        Ok(t) => t,
        Err(_) => return empty_obj(),
    };
    toks.push(";".to_string());
    let mut words: Vec<String> = Vec::new();
    for token in toks {
        let is_sep = !token.is_empty()
            && token
                .bytes()
                .all(|b| matches!(b, b';' | b'&' | b'|' | b'(' | b')' | b'\n'));
        if !is_sep {
            words.push(token);
            continue;
        }
        let mut args = std::mem::take(&mut words);
        let mut local: HashMap<String, String> = HashMap::new();
        while !args.is_empty()
            && (matches!(args[0].as_str(), "env" | "command" | "exec" | "sudo")
                || is_env_assignment_prefix(&args[0]))
        {
            let tok = args.remove(0);
            if let Some((k, v)) = tok.split_once('=') {
                local.insert(k.to_string(), v.to_string());
            } else {
                local.insert(tok, String::new());
            }
        }
        if args.is_empty() || basename_str(&args[0]) != "gh" {
            continue;
        }
        let target = if args.len() >= 3 && args[1] == "repo" && args[2] == "create" {
            create_target(&args[3..])
        } else if args.len() >= 2 && args[1] == "api" {
            match api_creation(&args[2..]) {
                Some(t) => t,
                None => continue,
            }
        } else {
            continue;
        };
        let reason = local
            .get("SISO_REPO_CREATE_REASON")
            .or_else(|| env_map.get("SISO_REPO_CREATE_REASON"))
            .map(|s| s.as_str())
            .unwrap_or("");
        let allow = local
            .get("SISO_ALLOW_REPO_CREATE")
            .or_else(|| env_map.get("SISO_ALLOW_REPO_CREATE"))
            .map(|s| s.as_str());
        if allow == Some("1") && is_valid_override_reason(reason) {
            continue;
        }
        if !registered(&target, env_map, here) {
            let mut inner = BTreeMap::new();
            inner.insert("hookEventName".to_string(), Json::Str(EVENT.to_string()));
            inner.insert("permissionDecision".to_string(), Json::Str("deny".to_string()));
            inner.insert(
                "permissionDecisionReason".to_string(),
                Json::Str(CREATE_REASON.to_string()),
            );
            let mut outer = BTreeMap::new();
            outer.insert("hookSpecificOutput".to_string(), Json::Obj(inner));
            return Json::Obj(outer);
        }
    }
    empty_obj()
}

// ============================================================================
// Core router.decide(payload, env, here)
// ============================================================================

fn decide(
    payload: &Json,
    env_map: &HashMap<String, String>,
    here: &Path,
    router_fallback: bool,
) -> Json {
    let obj = match payload.as_obj() {
        Some(o) => o,
        None => return empty_obj(),
    };
    let tool = match obj.get("tool_name").and_then(|v| v.as_str()) {
        Some(t) => t,
        None => return empty_obj(),
    };
    let ti = match obj.get("tool_input").and_then(|v| v.as_obj()) {
        Some(m) => m,
        None => return empty_obj(),
    };
    if tool == "Bash" {
        let decision = repo_guard(ti.get("command").and_then(|v| v.as_str()), env_map, here);
        if decision.as_obj().map(|m| !m.is_empty()).unwrap_or(false) {
            return decision;
        }
    }
    if env_map.get("SISO_DIET_RAW").map(|s| s.as_str()) == Some("1") {
        return empty_obj();
    }
    match tool {
        "Bash" => rewrite_bash(ti, env_map, here, router_fallback),
        "Grep" => advise_grep(ti),
        "Read" => advise_read(ti),
        _ => empty_obj(),
    }
}

// ============================================================================
// Unified Router / Antigravity mode (100% parity with diet-router.mjs)
// ============================================================================

fn unquote_sh_word(word: &str) -> Option<String> {
    let b = word.as_bytes();
    let n = b.len();
    let mut i = 0;
    let mut out = String::new();
    while i < n {
        if b[i] == b'\'' {
            let start = i + 1;
            let mut j = start;
            while j < n && b[j] != b'\'' {
                j += 1;
            }
            if j >= n {
                return None;
            }
            out.push_str(&word[start..j]);
            i = j + 1;
        } else if i + 3 <= n && &b[i..i + 3] == b"\"'\"" {
            out.push('\'');
            i += 3;
        } else if b[i].is_ascii_alphanumeric()
            || matches!(
                b[i],
                b'_' | b'@' | b'%' | b'+' | b'=' | b':' | b',' | b'.' | b'/' | b'-'
            )
        {
            out.push(b[i] as char);
            i += 1;
        } else {
            return None;
        }
    }
    Some(out)
}

fn match_router_cd(s: &str, allow_semi_or_nl: bool) -> Option<usize> {
    let b = s.as_bytes();
    let n = b.len();
    if n < 3 || &b[..2] != b"cd" || !matches!(b[2], b' ' | b'\t') {
        return None;
    }
    let mut i = 2;
    while i < n && matches!(b[i], b' ' | b'\t') {
        i += 1;
    }
    if i >= n {
        return None;
    }
    if b[i] == b'\'' {
        i += 1;
        let d0 = i;
        while i < n
            && !matches!(
                b[i],
                b'\'' | b'\n' | b'\r' | b';' | b'$' | b'`' | b'(' | b')' | b'|' | b'&' | b'<' | b'>' | b'\\'
            )
        {
            i += 1;
        }
        if i == d0 || i >= n || b[i] != b'\'' {
            return None;
        }
        i += 1;
    } else if b[i] == b'"' {
        i += 1;
        let d0 = i;
        while i < n
            && !matches!(
                b[i],
                b'"' | b'\n' | b'\r' | b';' | b'$' | b'`' | b'(' | b')' | b'|' | b'&' | b'<' | b'>' | b'\\'
            )
        {
            i += 1;
        }
        if i == d0 || i >= n || b[i] != b'"' {
            return None;
        }
        i += 1;
    } else if b[i] == b'$' {
        i += 1;
        if i >= n || !(b[i].is_ascii_alphabetic() || b[i] == b'_') {
            return None;
        }
        i += 1;
        while i < n && (b[i].is_ascii_alphanumeric() || b[i] == b'_') {
            i += 1;
        }
        if i < n && b[i] == b'/' {
            i += 1;
            while i < n
                && (b[i].is_ascii_alphanumeric()
                    || matches!(b[i], b'_' | b'.' | b'/' | b'@' | b'%' | b'+' | b':' | b',' | b'-'))
            {
                i += 1;
            }
        }
    } else {
        let d0 = i;
        while i < n
            && (b[i].is_ascii_alphanumeric()
                || matches!(
                    b[i],
                    b'_' | b'.' | b'/' | b'~' | b'@' | b'%' | b'+' | b':' | b',' | b'-'
                ))
        {
            i += 1;
        }
        if i == d0 {
            return None;
        }
    }
    while i < n && matches!(b[i], b' ' | b'\t') {
        i += 1;
    }
    if i + 2 <= n && &b[i..i + 2] == b"&&" {
        i += 2;
        let ws0 = i;
        while i < n && matches!(b[i], b' ' | b'\t') {
            i += 1;
        }
        if !allow_semi_or_nl && i == ws0 {
            return None;
        }
        return Some(i);
    }
    if allow_semi_or_nl && i < n && (b[i] == b';' || b[i] == b'\n') {
        i += 1;
        while i < n && matches!(b[i], b' ' | b'\t') {
            i += 1;
        }
        return Some(i);
    }
    None
}

fn checked_rewrite(payload: &Json, updated: &Json) -> Option<Json> {
    if payload.get("tool_name").and_then(|v| v.as_str()) != Some("Bash") {
        return None;
    }
    let original = payload.get("tool_input")?.as_obj()?;
    let upd_obj = updated.as_obj()?;
    let orig_cmd = original.get("command")?.as_str()?;
    let upd_cmd = upd_obj.get("command")?.as_str()?;

    for k in original.keys() {
        if k != "command" && original.get(k) != upd_obj.get(k) {
            return None;
        }
    }
    for k in upd_obj.keys() {
        if k != "command" && original.get(k) != upd_obj.get(k) {
            return None;
        }
    }

    let mut orig = orig_cmd.trim();
    let mut rest = upd_cmd;
    let subshell = rest.starts_with('(') && rest.ends_with(')');
    if subshell {
        if !orig.starts_with('(') || !orig.ends_with(')') || orig.len() < 2 || rest.len() < 2 {
            return None;
        }
        orig = orig[1..orig.len() - 1].trim();
        rest = rest[1..rest.len() - 1].trim();
    }
    let mut prefix = String::new();
    let cd_and = match_router_cd(rest, false);
    let cd_spill = if subshell {
        None
    } else {
        match_router_cd(rest, true)
    };
    let cd_is_and = cd_and.is_some();
    if let Some(len) = cd_and.or(cd_spill) {
        prefix.push_str(&rest[..len]);
        rest = &rest[len..];
    } else if subshell {
        return None;
    }
    while let Some(len) = match_safe_env(rest) {
        prefix.push_str(&rest[..len]);
        rest = &rest[len..];
    }

    // Check quiet-pass shape: ^(\S+) -- ([\s\S]*)$
    if (!cd_is_and && cd_spill.is_some()) == false {
        if let Some((bin, rhs)) = rest.split_once(" -- ") {
            if !bin.is_empty()
                && !bin.bytes().any(is_py_ws)
                && basename_str(bin) == "quiet-pass"
                && bin.starts_with('/')
                && is_runnable(Path::new(bin))
            {
                let core = rhs.trim();
                if !core.is_empty() && !has_unsafe(core) {
                    let rebuilt = format!("{}{}", prefix, core);
                    if rebuilt == orig || rebuilt == strip_trailing_stderr_merge(orig) {
                        return Some(updated.clone());
                    }
                }
            }
        }
    }

    // Check siso-spill shape: ^(\S+) run --label [\w.-]+ --sh ([\s\S]+)$
    if !subshell {
        if let Some((bin, after_bin)) = rest.split_once(" run --label ") {
            if !bin.is_empty()
                && !bin.bytes().any(is_py_ws)
                && basename_str(bin) == "siso-spill"
                && bin.starts_with('/')
                && is_runnable(Path::new(bin))
            {
                if let Some((label, rhs)) = after_bin.split_once(" --sh ") {
                    let label_ok = !label.is_empty()
                        && label
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'));
                    if label_ok && !rhs.is_empty() {
                        if let Some(core) = unquote_sh_word(rhs) {
                            if format!("{}{}", prefix, core) == orig {
                                return Some(updated.clone());
                            }
                        }
                    }
                }
            }
        }
    }

    None
}

fn sanitize(payload: &Json, output: &Json) -> Option<Json> {
    let specific = output.get("hookSpecificOutput")?.as_obj()?;
    if specific.get("hookEventName").and_then(|v| v.as_str()) != Some(EVENT) {
        return None;
    }
    let mut kept = BTreeMap::new();
    kept.insert("hookEventName".to_string(), Json::Str(EVENT.to_string()));
    if let Some(ctx) = specific.get("additionalContext").and_then(|v| v.as_str()) {
        if !ctx.is_empty() {
            kept.insert(
                "additionalContext".to_string(),
                Json::Str(ctx.chars().take(2000).collect()),
            );
        }
    }
    if specific.get("permissionDecision").and_then(|v| v.as_str()) == Some("allow") {
        if let Some(updated) = specific.get("updatedInput") {
            if let Some(rewrite) = checked_rewrite(payload, updated) {
                kept.insert("permissionDecision".to_string(), Json::Str("allow".to_string()));
                kept.insert("updatedInput".to_string(), rewrite);
                let reason = specific
                    .get("permissionDecisionReason")
                    .and_then(|v| v.as_str())
                    .filter(|s| !s.is_empty())
                    .unwrap_or("siso-diet");
                kept.insert(
                    "permissionDecisionReason".to_string(),
                    Json::Str(reason.chars().take(300).collect()),
                );
            }
        }
    }
    if kept.len() > 1 {
        let mut outer = BTreeMap::new();
        outer.insert("hookSpecificOutput".to_string(), Json::Obj(kept));
        Some(Json::Obj(outer))
    } else {
        None
    }
}

fn normalize(raw: &Json, is_agy: bool) -> Option<Json> {
    if !is_agy {
        if raw.get("tool_name").and_then(|v| v.as_str()) == Some("exec_command")
            && raw
                .get("tool_input")
                .and_then(|ti| ti.get("command"))
                .and_then(|v| v.as_str())
                .is_some()
        {
            let mut cloned = raw.as_obj()?.clone();
            cloned.insert("tool_name".to_string(), Json::Str("Bash".to_string()));
            return Some(Json::Obj(cloned));
        }
        return Some(raw.clone());
    }
    let tc = raw.get("toolCall")?;
    let name = tc.get("name")?.as_str()?;
    let args = tc.get("args")?.as_obj()?;
    if name == "run_command" {
        if args.get("IsDaemon") == Some(&Json::Bool(true)) {
            return None;
        }
        let cmd = args.get("CommandLine")?.as_str()?;
        let mut ti = BTreeMap::new();
        ti.insert("command".to_string(), Json::Str(cmd.to_string()));
        let mut out = BTreeMap::new();
        out.insert("tool_name".to_string(), Json::Str("Bash".to_string()));
        out.insert("tool_input".to_string(), Json::Obj(ti));
        return Some(Json::Obj(out));
    }
    if matches!(name, "read_file" | "view_file") {
        let fp = args
            .get("Path")
            .and_then(|v| v.as_str())
            .or_else(|| args.get("AbsolutePath").and_then(|v| v.as_str()))?;
        if matches!(args.get("StartLine"), Some(v) if !matches!(v, Json::Null)) {
            return None;
        }
        if matches!(args.get("EndLine"), Some(v) if !matches!(v, Json::Null)) {
            return None;
        }
        let mut ti = BTreeMap::new();
        ti.insert("file_path".to_string(), Json::Str(fp.to_string()));
        let mut out = BTreeMap::new();
        out.insert("tool_name".to_string(), Json::Str("Read".to_string()));
        out.insert("tool_input".to_string(), Json::Obj(ti));
        return Some(Json::Obj(out));
    }
    None
}

fn agy_hint_path(raw: &Json) -> Option<PathBuf> {
    let cid = raw.get("conversationId")?.as_str()?;
    if cid.len() < 4
        || cid.len() > 80
        || !cid
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return None;
    }
    Some(env::temp_dir().join(format!("siso-diet-agy-{}.txt", cid)))
}

fn stash_agy_hint(raw: &Json, hint_text: &str) {
    let path = match agy_hint_path(raw) {
        Some(p) => p,
        None => return,
    };
    let prev = fs::read_to_string(&path).unwrap_or_default();
    let merged: String = if !prev.is_empty() && !prev.contains(hint_text) {
        format!("{}\n{}", prev, hint_text).chars().take(2000).collect()
    } else {
        hint_text.chars().take(2000).collect()
    };
    let mut opts = OpenOptions::new();
    opts.write(true).create(true).truncate(true);
    #[cfg(unix)]
    opts.mode(0o600);
    if let Ok(mut f) = opts.open(&path) {
        let _ = f.write_all(merged.as_bytes());
    }
}

fn drain_agy_hint(raw: &Json) -> Json {
    let path = match agy_hint_path(raw) {
        Some(p) => p,
        None => return empty_obj(),
    };
    let content = match fs::read_to_string(&path) {
        Ok(s) => s,
        Err(_) => return empty_obj(),
    };
    let _ = fs::remove_file(&path);
    let trimmed = content.trim();
    if trimmed.is_empty() {
        return empty_obj();
    }
    let mut inner_sm = BTreeMap::new();
    inner_sm.insert("systemMessage".to_string(), Json::Str(trimmed.to_string()));
    let mut step = BTreeMap::new();
    step.insert("systemMessage".to_string(), Json::Obj(inner_sm));
    let mut out = BTreeMap::new();
    out.insert("injectSteps".to_string(), Json::Arr(vec![Json::Obj(step)]));
    Json::Obj(out)
}

fn format_agy(kept: Option<&Json>, raw: &Json) -> Json {
    let h = match kept.and_then(|k| k.get("hookSpecificOutput")) {
        Some(h) => h,
        None => return empty_obj(),
    };
    if h.get("permissionDecision").and_then(|v| v.as_str()) == Some("allow") {
        if let Some(cmd) = h
            .get("updatedInput")
            .and_then(|u| u.get("command"))
            .and_then(|v| v.as_str())
        {
            let reason = h
                .get("permissionDecisionReason")
                .and_then(|v| v.as_str())
                .unwrap_or("siso-diet");
            let mut ow = BTreeMap::new();
            ow.insert("CommandLine".to_string(), Json::Str(cmd.to_string()));
            let mut out = BTreeMap::new();
            out.insert("decision".to_string(), Json::Str("allow".to_string()));
            out.insert("overwrite".to_string(), Json::Obj(ow));
            out.insert("reason".to_string(), Json::Str(reason.to_string()));
            return Json::Obj(out);
        }
    }
    if let Some(ctx) = h.get("additionalContext").and_then(|v| v.as_str()) {
        if !ctx.is_empty() {
            stash_agy_hint(raw, ctx);
            let mut out = BTreeMap::new();
            out.insert("decision".to_string(), Json::Str("allow".to_string()));
            out.insert("reason".to_string(), Json::Str(ctx.to_string()));
            return Json::Obj(out);
        }
    }
    empty_obj()
}

// ============================================================================
// CLI helpers: --snippet, --bench, here resolution, main
// ============================================================================

fn resolve_here(env_map: &HashMap<String, String>) -> PathBuf {
    if let Some(h) = env_map.get("SISO_DIET_HERE") {
        if !h.is_empty() {
            return PathBuf::from(h);
        }
    }
    if let Some(s) = env_map.get("SISO_DIET_SELF") {
        if !s.is_empty() {
            let p = PathBuf::from(s);
            let canon = fs::canonicalize(&p).unwrap_or(p);
            if let Some(parent) = canon.parent() {
                return parent.to_path_buf();
            }
        }
    }
    if let Ok(exe) = env::current_exe() {
        let canon = fs::canonicalize(&exe).unwrap_or(exe);
        if let Some(parent) = canon.parent() {
            return parent.to_path_buf();
        }
    }
    PathBuf::from(".")
}

fn print_snippet() {
    println!("# Opt-in: merge into ~/.claude/settings.json. Keep every security/deny hook BEFORE siso-diet-hook,");
    println!("# so a guard sees (and can deny) the raw command first. Remove the placeholder strings.");
    println!(
        r#"{{
  "hooks": {{
    "PreToolUse": [
      {{
        "matcher": "Bash",
        "hooks": [
          "<your security guards stay FIRST, e.g. bash-guard>",
          {{
            "type": "command",
            "command": "siso-diet-hook",
            "timeout": 5
          }}
        ]
      }},
      {{
        "matcher": "Grep",
        "hooks": [
          {{
            "type": "command",
            "command": "siso-diet-hook",
            "timeout": 5
          }}
        ]
      }},
      {{
        "matcher": "Read",
        "hooks": [
          "<your read guards stay FIRST>",
          {{
            "type": "command",
            "command": "siso-diet-hook",
            "timeout": 5
          }}
        ]
      }}
    ]
  }}
}}"#
    );
}

fn run_bench(n: usize, env_map: &HashMap<String, String>, here: &Path) {
    let router_path = here
        .join("../tools/context_diet/router.py")
        .to_string_lossy()
        .into_owned();
    let payloads = vec![
        JsonParser::parse(r#"{"tool_name":"Bash","tool_input":{"command":"pytest -q tests"}}"#)
            .unwrap_or_else(|_| empty_obj()),
        JsonParser::parse(r#"{"tool_name":"Bash","tool_input":{"command":"git status | head"}}"#)
            .unwrap_or_else(|_| empty_obj()),
        JsonParser::parse(&format!(
            r#"{{"tool_name":"Read","tool_input":{{"file_path":{}}}}}"#,
            {
                let mut s = String::new();
                write_json_str(&mut s, &router_path);
                s
            }
        ))
        .unwrap_or_else(|_| empty_obj()),
    ];
    let t0 = Instant::now();
    for _ in 0..n {
        for p in &payloads {
            let _ = decide(p, env_map, here, false);
        }
    }
    let decide_ms = t0.elapsed().as_secs_f64() * 1000.0 / ((n * payloads.len()).max(1) as f64);

    let me = env::current_exe().unwrap_or_else(|_| PathBuf::from("siso-diet-hook"));
    let encoded: Vec<Vec<u8>> = payloads
        .iter()
        .map(|p| p.to_json_string(false).into_bytes())
        .collect();
    for data in &encoded {
        if let Ok(mut child) = Command::new(&me)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            if let Some(mut stdin) = child.stdin.take() {
                let _ = stdin.write_all(data);
            }
            let _ = child.wait();
        }
    }
    let mut walls = Vec::with_capacity(n);
    for i in 0..n {
        let data = &encoded[i % encoded.len()];
        let ts = Instant::now();
        if let Ok(mut child) = Command::new(&me)
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            if let Some(mut stdin) = child.stdin.take() {
                let _ = stdin.write_all(data);
            }
            let _ = child.wait();
        }
        walls.push(ts.elapsed().as_secs_f64() * 1000.0);
    }
    walls.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let min_v = walls.first().copied().unwrap_or(0.0);
    let p50 = walls.get(walls.len() / 2).copied().unwrap_or(0.0);
    let p95 = walls
        .get(((walls.len() as f64 * 0.95) as usize).min(walls.len().saturating_sub(1)))
        .copied()
        .unwrap_or(0.0);
    println!(
        "decision {:.3} ms/call; hook wall (spawn+decide) min {:.1} p50 {:.1} p95 {:.1} ms over {} runs",
        decide_ms, min_v, p50, p95, n
    );
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let mut env_map: HashMap<String, String> = env::vars().collect();
    let here = resolve_here(&env_map);

    if args.first().map(|s| s.as_str()) == Some("--version") {
        println!("{}", VERSION);
        process::exit(0);
    }
    if matches!(args.first().map(|s| s.as_str()), Some("-h" | "--help")) {
        println!("{}", DOC);
        process::exit(0);
    }
    if args.first().map(|s| s.as_str()) == Some("--snippet") {
        print_snippet();
        process::exit(0);
    }
    if args.first().map(|s| s.as_str()) == Some("--bench") {
        let n = args
            .get(1)
            .and_then(|s| s.parse::<usize>().ok())
            .filter(|&v| v > 0)
            .unwrap_or(30);
        run_bench(n, &env_map, &here);
        process::exit(0);
    }

    let flag_router = args.iter().any(|a| a == "--router");
    let flag_agy = args.iter().any(|a| a == "--agy");
    let flag_agy_drain = args.iter().any(|a| a == "--agy-drain");
    let flag_no_spill = args.iter().any(|a| a == "--no-spill");

    if flag_no_spill {
        env_map.insert("SISO_DIET_SPILL".to_string(), "0".to_string());
    }

    let mut input = String::new();
    let _ = io::stdin().read_to_string(&mut input);
    let raw_input = if input.trim().is_empty() { "{}" } else { &input };

    let stdout = io::stdout();
    let mut out = stdout.lock();

    if flag_agy_drain {
        let parsed = JsonParser::parse(raw_input).unwrap_or_else(|_| empty_obj());
        let drained = drain_agy_hint(&parsed);
        let _ = out.write_all(drained.to_json_string(false).as_bytes());
        let _ = out.flush();
        process::exit(0);
    }

    if flag_router || flag_agy {
        let parsed = match JsonParser::parse(raw_input) {
            Ok(v) => v,
            Err(_) => {
                if flag_agy {
                    let _ = out.write_all(b"{}");
                    let _ = out.flush();
                }
                process::exit(0);
            }
        };
        let is_agy = flag_agy
            || parsed
                .get("toolCall")
                .map(|v| v.is_truthy())
                .unwrap_or(false);
        let payload = match normalize(&parsed, is_agy) {
            Some(p) => p,
            None => {
                if is_agy {
                    let _ = out.write_all(b"{}");
                    let _ = out.flush();
                }
                process::exit(0);
            }
        };
        let decision = decide(&payload, &env_map, &here, true);
        let kept = sanitize(&payload, &decision);
        if is_agy {
            let formatted = format_agy(kept.as_ref(), &parsed);
            let _ = out.write_all(formatted.to_json_string(false).as_bytes());
            let _ = out.flush();
        } else if let Some(k) = kept {
            let _ = out.write_all(k.to_json_string(false).as_bytes());
            let _ = out.flush();
        }
        process::exit(0);
    }

    // Default mode: 100% parity with bin/siso-diet-hook + tools/context_diet/router.py
    let result = match JsonParser::parse(raw_input) {
        Ok(payload) => decide(&payload, &env_map, &here, false),
        Err(_) => empty_obj(),
    };
    let _ = out.write_all(result.to_json_string(true).as_bytes());
    let _ = out.flush();
    process::exit(0);
}
