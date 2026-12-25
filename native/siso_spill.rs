#![forbid(unsafe_code)]

use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
#[cfg(unix)]
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{self, Command, Stdio};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const VERSION: &str = "siso-spill 1.0";
const DEFAULT_CAP: usize = 4000;
const MIN_CAP: usize = 500;
const HEAD_FRAC: f64 = 0.6;
const TAIL_FRAC: f64 = 0.3;
const TTL_H: f64 = 72.0;
const METER_MAX: u64 = 1024 * 1024;
const CHUNK: usize = 1 << 16;
const EXIT_USAGE: i32 = 2;

const USAGE_SHORT: &str = r#"siso-spill: cap a READ-ONLY command's output and keep the rest behind a content-addressed handle.

  siso-spill run  [--cap N] [--label L] (--sh 'CMD' | -- ARGV...)  run; print <= cap bytes; spill the rest
  siso-spill show HANDLE [--lines A:B | --grep PAT [-C N]] [--cap N] bounded, line-numbered view of a spilled blob
  siso-spill cat  HANDLE [--bytes A:B]                              the EXACT bytes (sha256-verified), uncapped
  siso-spill path HANDLE                                            the blob's path
  siso-spill gc   [--max-age-h 72]                                  delete blobs older than the TTL
  siso-spill stats [--json]                                         spills, fetches, re-fetch rate (numbers only)
  siso-spill measure [--claude DIR..] [--codex DIR..] [--json]      before/after bytes on recorded command shapes"#;

const DOC: &str = r#"siso-spill: cap a READ-ONLY command's output and keep the rest behind a content-addressed handle.

  siso-spill run  [--cap N] [--label L] (--sh 'CMD' | -- ARGV...)  run; print <= cap bytes; spill the rest
  siso-spill show HANDLE [--lines A:B | --grep PAT [-C N]] [--cap N] bounded, line-numbered view of a spilled blob
  siso-spill cat  HANDLE [--bytes A:B]                              the EXACT bytes (sha256-verified), uncapped
  siso-spill path HANDLE                                            the blob's path
  siso-spill gc   [--max-age-h 72]                                  delete blobs older than the TTL
  siso-spill stats [--json]                                         spills, fetches, re-fetch rate (numbers only)
  siso-spill measure [--claude DIR..] [--codex DIR..] [--json]      before/after bytes on recorded command shapes

Contract (each is a test in bin/tests/test_siso_spill.py):
  - Exit 0 and stdout <= cap: printed verbatim, nothing stored.
  - Exit 0 and stdout > cap: the blob goes to $SISO_SPILL_DIR/<sha256[:16]> (0600, written atomically). The caller sees
    a head (~60% of cap), ONE handle line, then a tail (~30%), cut on line boundaries.
  - Exit != 0: stdout is printed IN FULL, never capped, never stored. A failure's output is never hidden.
  - stderr is always passed through verbatim on stderr, success or failure.
  - The exit code is always the command's own (a signal N becomes 128+N, like a shell).
  - Fail open: if the store cannot be written, or the blob is over the store budget, the full output is printed.
  - `cat` re-hashes the blob and refuses (exit 2) if the bytes no longer match the handle, so a handle returns the
    exact bytes or nothing.
Privacy: the store holds output the agent asked for, locally (0700 dir, 0600 files, 72 h TTL). The meter
($SISO_SPILL_DIR/.meter.jsonl) holds numbers, a program-name enum and the content hash: never command or output text."#;

// ============================================================================
// Pure-Rust FIPS 180-4 SHA-256 (zero external crates, forbid(unsafe_code))
// ============================================================================

struct Sha256 {
    state: [u32; 8],
    buf: [u8; 64],
    buf_len: usize,
    total_len: u64,
}

impl Sha256 {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    ];

    fn new() -> Self {
        Self {
            state: [
                0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
                0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
            ],
            buf: [0u8; 64],
            buf_len: 0,
            total_len: 0,
        }
    }

    fn compress(state: &mut [u32; 8], block: &[u8; 64]) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                block[i * 4],
                block[i * 4 + 1],
                block[i * 4 + 2],
                block[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(Self::K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        state[0] = state[0].wrapping_add(a);
        state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c);
        state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e);
        state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g);
        state[7] = state[7].wrapping_add(h);
    }

    fn update(&mut self, mut data: &[u8]) {
        self.total_len = self.total_len.wrapping_add(data.len() as u64);
        if self.buf_len > 0 {
            let need = 64 - self.buf_len;
            let take = need.min(data.len());
            self.buf[self.buf_len..self.buf_len + take].copy_from_slice(&data[..take]);
            self.buf_len += take;
            data = &data[take..];
            if self.buf_len == 64 {
                let block = self.buf;
                Self::compress(&mut self.state, &block);
                self.buf_len = 0;
            }
        }
        while data.len() >= 64 {
            let mut block = [0u8; 64];
            block.copy_from_slice(&data[..64]);
            Self::compress(&mut self.state, &block);
            data = &data[64..];
        }
        if !data.is_empty() {
            self.buf[..data.len()].copy_from_slice(data);
            self.buf_len = data.len();
        }
    }

    fn finalize_hex(mut self) -> String {
        let bit_len = self.total_len.wrapping_mul(8);
        self.buf[self.buf_len] = 0x80;
        self.buf_len += 1;
        if self.buf_len > 56 {
            for b in &mut self.buf[self.buf_len..64] {
                *b = 0;
            }
            let block = self.buf;
            Self::compress(&mut self.state, &block);
            self.buf = [0u8; 64];
            self.buf_len = 0;
        } else {
            for b in &mut self.buf[self.buf_len..56] {
                *b = 0;
            }
        }
        self.buf[56..64].copy_from_slice(&bit_len.to_be_bytes());
        let block = self.buf;
        Self::compress(&mut self.state, &block);
        let mut hex = String::with_capacity(64);
        for word in self.state {
            hex.push_str(&format!("{:08x}", word));
        }
        hex
    }
}

fn sha256_bytes_hex(data: &[u8]) -> String {
    let mut h = Sha256::new();
    h.update(data);
    h.finalize_hex()
}

// ============================================================================
// Pure-Rust PikeVM / Thompson NFA Regex Engine for `show --grep PAT`
// ============================================================================

#[derive(Clone, Debug)]
enum CharClassItem {
    Single(char),
    Range(char, char),
    Digit,
    NotDigit,
    Word,
    NotWord,
    Space,
    NotSpace,
}

#[derive(Clone, Debug)]
struct CharClass {
    negated: bool,
    items: Vec<CharClassItem>,
}

impl CharClass {
    fn matches(&self, c: char) -> bool {
        let mut hit = false;
        for item in &self.items {
            let m = match item {
                CharClassItem::Single(x) => c == *x,
                CharClassItem::Range(a, b) => c >= *a && c <= *b,
                CharClassItem::Digit => c.is_ascii_digit(),
                CharClassItem::NotDigit => !c.is_ascii_digit(),
                CharClassItem::Word => c.is_ascii_alphanumeric() || c == '_',
                CharClassItem::NotWord => !(c.is_ascii_alphanumeric() || c == '_'),
                CharClassItem::Space => matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0b' | '\x0c'),
                CharClassItem::NotSpace => !matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0b' | '\x0c'),
            };
            if m {
                hit = true;
                break;
            }
        }
        if self.negated { !hit } else { hit }
    }
}

#[derive(Clone, Debug)]
enum Ast {
    Empty,
    Lit(char),
    Any,
    Class(CharClass),
    AnchorStart,
    AnchorEnd,
    WordBoundary(bool),
    Seq(Vec<Ast>),
    Alt(Vec<Ast>),
    Repeat {
        inner: Box<Ast>,
        min: usize,
        max: Option<usize>,
    },
}

struct RegexParser {
    chars: Vec<char>,
    pos: usize,
}

impl RegexParser {
    fn parse(pat: &str) -> Result<Ast, String> {
        let mut p = Self {
            chars: pat.chars().collect(),
            pos: 0,
        };
        let ast = p.parse_alt()?;
        if p.pos != p.chars.len() {
            return Err(format!("unexpected '{}'", p.chars[p.pos]));
        }
        Ok(ast)
    }

    fn peek(&self) -> Option<char> {
        self.chars.get(self.pos).copied()
    }

    fn parse_alt(&mut self) -> Result<Ast, String> {
        let mut branches = vec![self.parse_seq()?];
        while self.peek() == Some('|') {
            self.pos += 1;
            branches.push(self.parse_seq()?);
        }
        if branches.len() == 1 {
            Ok(branches.pop().unwrap())
        } else {
            Ok(Ast::Alt(branches))
        }
    }

    fn parse_seq(&mut self) -> Result<Ast, String> {
        let mut items = Vec::new();
        while let Some(c) = self.peek() {
            if c == ')' || c == '|' {
                break;
            }
            items.push(self.parse_quant()?);
        }
        match items.len() {
            0 => Ok(Ast::Empty),
            1 => Ok(items.pop().unwrap()),
            _ => Ok(Ast::Seq(items)),
        }
    }

    fn parse_quant(&mut self) -> Result<Ast, String> {
        let atom = self.parse_atom()?;
        if let Some(c) = self.peek() {
            let (min, max) = match c {
                '*' => {
                    self.pos += 1;
                    (0, None)
                }
                '+' => {
                    self.pos += 1;
                    (1, None)
                }
                '?' => {
                    self.pos += 1;
                    (0, Some(1))
                }
                '{' => {
                    if let Some((mn, mx)) = self.try_parse_brace_quant()? {
                        (mn, mx)
                    } else {
                        return Ok(atom);
                    }
                }
                _ => return Ok(atom),
            };
            // Optional lazy '?' modifier (search matchability is identical)
            if self.peek() == Some('?') {
                self.pos += 1;
            }
            return Ok(Ast::Repeat {
                inner: Box::new(atom),
                min,
                max,
            });
        }
        Ok(atom)
    }

    fn try_parse_brace_quant(&mut self) -> Result<Option<(usize, Option<usize>)>, String> {
        let save = self.pos;
        self.pos += 1; // '{'
        let n1 = self.read_uint();
        let min = match n1 {
            Some(v) => v,
            None => {
                self.pos = save;
                return Ok(None);
            }
        };
        let max = if self.peek() == Some(',') {
            self.pos += 1;
            if self.peek() == Some('}') {
                None
            } else {
                match self.read_uint() {
                    Some(v) => Some(v),
                    None => {
                        self.pos = save;
                        return Ok(None);
                    }
                }
            }
        } else {
            Some(min)
        };
        if self.peek() != Some('}') {
            self.pos = save;
            return Ok(None);
        }
        self.pos += 1;
        if let Some(mx) = max {
            if mx < min {
                return Err("min repeat greater than max repeat".to_string());
            }
            if mx > 1000 {
                return Err("repeat count too large".to_string());
            }
        }
        if min > 1000 {
            return Err("repeat count too large".to_string());
        }
        Ok(Some((min, max)))
    }

    fn read_uint(&mut self) -> Option<usize> {
        let start = self.pos;
        let mut val: usize = 0;
        while let Some(c) = self.peek() {
            if let Some(d) = c.to_digit(10) {
                val = val.saturating_mul(10).saturating_add(d as usize);
                self.pos += 1;
            } else {
                break;
            }
        }
        if self.pos > start { Some(val) } else { None }
    }

    fn parse_atom(&mut self) -> Result<Ast, String> {
        let c = self.peek().ok_or_else(|| "unexpected end".to_string())?;
        match c {
            '*' | '+' | '?' => Err(format!("nothing to repeat at '{}'", c)),
            '.' => {
                self.pos += 1;
                Ok(Ast::Any)
            }
            '^' => {
                self.pos += 1;
                Ok(Ast::AnchorStart)
            }
            '$' => {
                self.pos += 1;
                Ok(Ast::AnchorEnd)
            }
            '(' => {
                self.pos += 1;
                if self.peek() == Some('?') && self.chars.get(self.pos + 1) == Some(&':') {
                    self.pos += 2;
                }
                let inner = self.parse_alt()?;
                if self.peek() != Some(')') {
                    return Err("unterminated subpattern".to_string());
                }
                self.pos += 1;
                Ok(inner)
            }
            '[' => self.parse_class(),
            '\\' => {
                self.pos += 1;
                let e = self.peek().ok_or_else(|| "bad escape at end of pattern".to_string())?;
                self.pos += 1;
                match e {
                    'd' => Ok(Ast::Class(CharClass { negated: false, items: vec![CharClassItem::Digit] })),
                    'D' => Ok(Ast::Class(CharClass { negated: false, items: vec![CharClassItem::NotDigit] })),
                    'w' => Ok(Ast::Class(CharClass { negated: false, items: vec![CharClassItem::Word] })),
                    'W' => Ok(Ast::Class(CharClass { negated: false, items: vec![CharClassItem::NotWord] })),
                    's' => Ok(Ast::Class(CharClass { negated: false, items: vec![CharClassItem::Space] })),
                    'S' => Ok(Ast::Class(CharClass { negated: false, items: vec![CharClassItem::NotSpace] })),
                    'b' => Ok(Ast::WordBoundary(true)),
                    'B' => Ok(Ast::WordBoundary(false)),
                    'n' => Ok(Ast::Lit('\n')),
                    't' => Ok(Ast::Lit('\t')),
                    'r' => Ok(Ast::Lit('\r')),
                    other => Ok(Ast::Lit(other)),
                }
            }
            other => {
                self.pos += 1;
                Ok(Ast::Lit(other))
            }
        }
    }

    fn parse_class(&mut self) -> Result<Ast, String> {
        self.pos += 1; // '['
        let mut negated = false;
        if self.peek() == Some('^') {
            negated = true;
            self.pos += 1;
        }
        let mut items = Vec::new();
        let mut first = true;
        while let Some(c) = self.peek() {
            if c == ']' && !first {
                self.pos += 1;
                return Ok(Ast::Class(CharClass { negated, items }));
            }
            first = false;
            let start_item = self.parse_class_atom()?;
            if self.peek() == Some('-') && self.chars.get(self.pos + 1).is_some_and(|&x| x != ']') {
                if let CharClassItem::Single(a) = start_item {
                    self.pos += 1; // '-'
                    let end_item = self.parse_class_atom()?;
                    if let CharClassItem::Single(b) = end_item {
                        if a > b {
                            return Err("bad character range".to_string());
                        }
                        items.push(CharClassItem::Range(a, b));
                        continue;
                    } else {
                        items.push(CharClassItem::Single(a));
                        items.push(CharClassItem::Single('-'));
                        items.push(end_item);
                        continue;
                    }
                }
            }
            items.push(start_item);
        }
        Err("unterminated character set".to_string())
    }

    fn parse_class_atom(&mut self) -> Result<CharClassItem, String> {
        let c = self.peek().ok_or_else(|| "unterminated character set".to_string())?;
        self.pos += 1;
        if c == '\\' {
            let e = self.peek().ok_or_else(|| "bad escape".to_string())?;
            self.pos += 1;
            match e {
                'd' => Ok(CharClassItem::Digit),
                'D' => Ok(CharClassItem::NotDigit),
                'w' => Ok(CharClassItem::Word),
                'W' => Ok(CharClassItem::NotWord),
                's' => Ok(CharClassItem::Space),
                'S' => Ok(CharClassItem::NotSpace),
                'n' => Ok(CharClassItem::Single('\n')),
                't' => Ok(CharClassItem::Single('\t')),
                'r' => Ok(CharClassItem::Single('\r')),
                other => Ok(CharClassItem::Single(other)),
            }
        } else {
            Ok(CharClassItem::Single(c))
        }
    }
}

#[derive(Clone, Debug)]
enum Inst {
    Char(char),
    Any,
    Class(CharClass),
    AnchorStart,
    AnchorEnd,
    WordBoundary(bool),
    Split(usize, usize),
    Jmp(usize),
    Match,
}

struct Regex {
    prog: Vec<Inst>,
}

impl Regex {
    fn compile(pat: &str) -> Result<Self, String> {
        let ast = RegexParser::parse(pat)?;
        let mut prog = Vec::new();
        Self::emit(&ast, &mut prog);
        prog.push(Inst::Match);
        Ok(Self { prog })
    }

    fn emit(ast: &Ast, prog: &mut Vec<Inst>) {
        match ast {
            Ast::Empty => {}
            Ast::Lit(c) => prog.push(Inst::Char(*c)),
            Ast::Any => prog.push(Inst::Any),
            Ast::Class(cc) => prog.push(Inst::Class(cc.clone())),
            Ast::AnchorStart => prog.push(Inst::AnchorStart),
            Ast::AnchorEnd => prog.push(Inst::AnchorEnd),
            Ast::WordBoundary(w) => prog.push(Inst::WordBoundary(*w)),
            Ast::Seq(items) => {
                for item in items {
                    Self::emit(item, prog);
                }
            }
            Ast::Alt(branches) => {
                if branches.is_empty() {
                    return;
                }
                let mut jumps_to_end = Vec::new();
                for (idx, br) in branches.iter().enumerate() {
                    if idx + 1 < branches.len() {
                        let split_idx = prog.len();
                        prog.push(Inst::Split(0, 0));
                        let left_start = prog.len();
                        Self::emit(br, prog);
                        let jmp_idx = prog.len();
                        prog.push(Inst::Jmp(0));
                        jumps_to_end.push(jmp_idx);
                        let right_start = prog.len();
                        prog[split_idx] = Inst::Split(left_start, right_start);
                    } else {
                        Self::emit(br, prog);
                    }
                }
                let end = prog.len();
                for j in jumps_to_end {
                    prog[j] = Inst::Jmp(end);
                }
            }
            Ast::Repeat { inner, min, max } => {
                for _ in 0..*min {
                    Self::emit(inner, prog);
                }
                match max {
                    None => {
                        let split_idx = prog.len();
                        prog.push(Inst::Split(0, 0));
                        let body_start = prog.len();
                        Self::emit(inner, prog);
                        prog.push(Inst::Jmp(split_idx));
                        let end = prog.len();
                        prog[split_idx] = Inst::Split(body_start, end);
                    }
                    Some(mx) => {
                        for _ in *min..*mx {
                            let split_idx = prog.len();
                            prog.push(Inst::Split(0, 0));
                            let body_start = prog.len();
                            Self::emit(inner, prog);
                            let end = prog.len();
                            prog[split_idx] = Inst::Split(body_start, end);
                        }
                    }
                }
            }
        }
    }

    fn is_word_char(c: char) -> bool {
        c.is_ascii_alphanumeric() || c == '_'
    }

    fn add_state(
        &self,
        list: &mut Vec<usize>,
        visited: &mut [u32],
        gen: u32,
        pc: usize,
        chars: &[char],
        pos: usize,
    ) {
        if visited[pc] == gen {
            return;
        }
        visited[pc] = gen;
        match &self.prog[pc] {
            Inst::Jmp(to) => self.add_state(list, visited, gen, *to, chars, pos),
            Inst::Split(a, b) => {
                self.add_state(list, visited, gen, *a, chars, pos);
                self.add_state(list, visited, gen, *b, chars, pos);
            }
            Inst::AnchorStart => {
                if pos == 0 {
                    self.add_state(list, visited, gen, pc + 1, chars, pos);
                }
            }
            Inst::AnchorEnd => {
                if pos == chars.len() {
                    self.add_state(list, visited, gen, pc + 1, chars, pos);
                }
            }
            Inst::WordBoundary(want_boundary) => {
                let left = pos > 0 && Self::is_word_char(chars[pos - 1]);
                let right = pos < chars.len() && Self::is_word_char(chars[pos]);
                if (left != right) == *want_boundary {
                    self.add_state(list, visited, gen, pc + 1, chars, pos);
                }
            }
            _ => list.push(pc),
        }
    }

    fn is_match(&self, text: &str) -> bool {
        let chars: Vec<char> = text.chars().collect();
        let mut cur: Vec<usize> = Vec::new();
        let mut next: Vec<usize> = Vec::new();
        let mut visited = vec![0u32; self.prog.len()];
        let mut gen: u32 = 1;

        for pos in 0..=chars.len() {
            // Unanchored search: allow starting a match at every position
            self.add_state(&mut cur, &mut visited, gen, 0, &chars, pos);
            for &pc in &cur {
                if matches!(self.prog[pc], Inst::Match) {
                    return true;
                }
            }
            if pos == chars.len() {
                break;
            }
            let c = chars[pos];
            gen = gen.wrapping_add(1);
            if gen == 0 {
                visited.fill(0);
                gen = 1;
            }
            next.clear();
            for &pc in &cur {
                let matched = match &self.prog[pc] {
                    Inst::Char(x) => c == *x,
                    Inst::Any => c != '\n',
                    Inst::Class(cc) => cc.matches(c),
                    _ => false,
                };
                if matched {
                    self.add_state(&mut next, &mut visited, gen, pc + 1, &chars, pos + 1);
                }
            }
            std::mem::swap(&mut cur, &mut next);
        }
        false
    }
}

// ============================================================================
// Formatting, store, meter, render
// ============================================================================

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

fn json_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn store_dir() -> PathBuf {
    if let Ok(d) = env::var("SISO_SPILL_DIR") {
        if !d.is_empty() {
            return PathBuf::from(d);
        }
    }
    let home = env::var("HOME").unwrap_or_else(|_| ".".to_string());
    PathBuf::from(home).join(".cache").join("siso-spill")
}

fn store_budget() -> u64 {
    let mb: u64 = env::var("SISO_SPILL_MAX_MB")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(200);
    mb.saturating_mul(1024 * 1024)
}

fn sanitize_label(raw: &str) -> String {
    if raw.is_empty() {
        return String::new();
    }
    let b = raw.as_bytes();
    let ok = b.len() <= 24
        && b[0].is_ascii_lowercase()
        && b[1..]
            .iter()
            .all(|&c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-');
    if ok {
        raw.to_string()
    } else {
        "other".to_string()
    }
}

fn unix_now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn meter_line(fields_json_without_braces: &str) {
    let d = store_dir();
    if !d.is_dir() {
        return;
    }
    let p = d.join(".meter.jsonl");
    if let Ok(meta) = fs::metadata(&p) {
        if meta.len() > METER_MAX {
            if let Ok(mut f) = File::open(&p) {
                let seek_to = meta.len().saturating_sub(METER_MAX / 2);
                if f.seek(SeekFrom::Start(seek_to)).is_ok() {
                    let mut buf = Vec::new();
                    if f.read_to_end(&mut buf).is_ok() {
                        let keep = match buf.iter().position(|&b| b == b'\n') {
                            Some(pos) => &buf[pos + 1..],
                            None => &buf[..],
                        };
                        let _ = fs::write(&p, keep);
                    }
                }
            }
        }
    }
    let mut opts = OpenOptions::new();
    opts.write(true).create(true).append(true);
    #[cfg(unix)]
    opts.mode(0o600);
    if let Ok(mut f) = opts.open(&p) {
        let line = format!("{{\"t\":{},{}}}\n", unix_now_secs(), fields_json_without_braces);
        let _ = f.write_all(line.as_bytes());
    }
}

fn store_bytes(d: &Path) -> u64 {
    let mut total = 0u64;
    let rd = match fs::read_dir(d) {
        Ok(r) => r,
        Err(_) => return 0,
    };
    for entry in rd.flatten() {
        let name = entry.file_name();
        if let Some(s) = name.to_str() {
            if !s.starts_with('.') {
                if let Ok(m) = entry.metadata() {
                    total = total.saturating_add(m.len());
                }
            }
        }
    }
    total
}

fn gc(max_age_h: f64) -> usize {
    let d = store_dir();
    if !d.is_dir() {
        return 0;
    }
    let now = SystemTime::now();
    let max_age = Duration::from_secs_f64((max_age_h * 3600.0).max(0.0));
    let tmp_age = Duration::from_secs(3600);
    let mut removed = 0usize;
    let rd = match fs::read_dir(&d) {
        Ok(r) => r,
        Err(_) => return 0,
    };
    for entry in rd.flatten() {
        let name = entry.file_name();
        let s = match name.to_str() {
            Some(s) => s,
            None => continue,
        };
        let stale_tmp = s.starts_with(".tmp-");
        if s.starts_with('.') && !stale_tmp {
            continue;
        }
        let path = entry.path();
        let meta = match fs::metadata(&path) {
            Ok(m) if m.is_file() => m,
            _ => continue,
        };
        let age = meta
            .modified()
            .ok()
            .and_then(|mt| now.duration_since(mt).ok())
            .unwrap_or(Duration::ZERO);
        if age > max_age || (stale_tmp && age > tmp_age) {
            if fs::remove_file(&path).is_ok() {
                removed += 1;
            }
        }
    }
    removed
}

fn create_store_dir(d: &Path) -> io::Result<()> {
    if d.is_dir() {
        return Ok(());
    }
    let mut builder = fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    builder.mode(0o700);
    builder.create(d)?;
    #[cfg(unix)]
    {
        let _ = fs::set_permissions(d, fs::Permissions::from_mode(0o700));
    }
    Ok(())
}

fn create_temp_blob(d: &Path) -> io::Result<(File, PathBuf)> {
    let pid = process::id();
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|dur| dur.as_nanos())
        .unwrap_or(0);
    for attempt in 0u64..1000 {
        let path = d.join(format!(".tmp-{}-{}-{}", pid, nanos, attempt));
        let mut opts = OpenOptions::new();
        opts.read(true).write(true).create_new(true);
        #[cfg(unix)]
        opts.mode(0o600);
        match opts.open(&path) {
            Ok(f) => {
                #[cfg(unix)]
                {
                    let _ = f.set_permissions(fs::Permissions::from_mode(0o600));
                }
                return Ok((f, path));
            }
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "could not allocate temp blob",
    ))
}

fn put_file(tmp: &Path, digest_hex: &str) -> io::Result<String> {
    let h = &digest_hex[..16];
    let target = store_dir().join(h);
    if target.exists() {
        let _ = fs::remove_file(tmp);
        if let Ok(f) = OpenOptions::new().write(true).open(&target) {
            let _ = f.set_modified(SystemTime::now());
        }
    } else {
        fs::rename(tmp, &target)?;
    }
    Ok(h.to_string())
}

fn is_valid_handle(h: &str) -> bool {
    (6..=16).contains(&h.len())
        && h.bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}

fn resolve_handle(handle: &str) -> Result<PathBuf, String> {
    if !is_valid_handle(handle) {
        return Err("bad handle (expect 6-16 hex chars)".to_string());
    }
    let d = store_dir();
    let mut hits = Vec::new();
    if let Ok(rd) = fs::read_dir(&d) {
        for entry in rd.flatten() {
            let name = entry.file_name();
            if let Some(s) = name.to_str() {
                if !s.starts_with('.') && s.starts_with(handle) {
                    hits.push(s.to_string());
                }
            }
        }
    }
    if hits.len() == 1 {
        Ok(d.join(&hits[0]))
    } else if hits.is_empty() {
        Err(format!("handle {} not found (expired? re-run the command)", handle))
    } else {
        Err(format!("handle {} is ambiguous; give more hex digits", handle))
    }
}

fn split_lines_bytes(data: &[u8]) -> Vec<&[u8]> {
    let mut out = Vec::new();
    let mut start = 0;
    for (i, &b) in data.iter().enumerate() {
        if b == b'\n' {
            out.push(&data[start..=i]);
            start = i + 1;
        }
    }
    if start < data.len() {
        out.push(&data[start..]);
    }
    out
}

fn take_lines_count(lines: &[&[u8]], budget: usize) -> usize {
    let mut n = 0;
    let mut used = 0;
    for ln in lines {
        if used + ln.len() > budget {
            break;
        }
        used += ln.len();
        n += 1;
    }
    n
}

fn take_lines_rev_count(lines: &[&[u8]], budget: usize) -> usize {
    let mut n = 0;
    let mut used = 0;
    for ln in lines.iter().rev() {
        if used + ln.len() > budget {
            break;
        }
        used += ln.len();
        n += 1;
    }
    n
}

fn render_blob(path: &Path, size: u64, cap: usize, handle: &str, label: &str) -> io::Result<Vec<u8>> {
    let mut f = File::open(path)?;
    let hb = (cap as f64 * HEAD_FRAC) as usize;
    let tb = (cap as f64 * TAIL_FRAC) as usize;

    let mut total_lines: u64 = 0;
    let mut last_byte: Option<u8> = None;
    let mut buf = vec![0u8; CHUNK];
    loop {
        let n = f.read(&mut buf)?;
        if n == 0 {
            break;
        }
        total_lines += buf[..n].iter().filter(|&&b| b == b'\n').count() as u64;
        last_byte = Some(buf[n - 1]);
    }
    if let Some(lb) = last_byte {
        if lb != b'\n' {
            total_lines += 1;
        }
    }

    f.seek(SeekFrom::Start(0))?;
    let mut head_raw = vec![0u8; (hb + 1).min(size as usize)];
    let mut head_read = 0;
    while head_read < head_raw.len() {
        let n = f.read(&mut head_raw[head_read..])?;
        if n == 0 {
            break;
        }
        head_read += n;
    }
    head_raw.truncate(head_read);

    let tail_off = size.saturating_sub((tb + 1) as u64);
    f.seek(SeekFrom::Start(tail_off))?;
    let mut tail_raw = Vec::new();
    f.read_to_end(&mut tail_raw)?;

    let head_lines = split_lines_bytes(&head_raw);
    let nh = take_lines_count(&head_lines, hb);
    let mut head = Vec::new();
    let partial_head;
    if nh == 0 {
        let take = hb.min(head_raw.len());
        head.extend_from_slice(&head_raw[..take]);
        partial_head = true;
    } else {
        for ln in &head_lines[..nh] {
            head.extend_from_slice(ln);
        }
        partial_head = false;
    }

    let mut tail_lines = split_lines_bytes(&tail_raw);
    if size > (tb + 1) as u64 && !tail_lines.is_empty() {
        tail_lines.remove(0);
    }
    let nt = take_lines_rev_count(&tail_lines, tb);
    let mut tail = Vec::new();
    if nt > 0 {
        for ln in &tail_lines[tail_lines.len() - nt..] {
            tail.extend_from_slice(ln);
        }
    }

    let a = (nh as u64) + 1;
    let b = a.max(total_lines.saturating_sub(nt as u64));
    let lab = if label.is_empty() {
        String::new()
    } else {
        format!("{} ", label)
    };
    let where_str = if partial_head {
        format!(
            "showing bytes 0-{}; More: siso-spill cat {} --bytes {}:{}",
            head.len(),
            handle,
            head.len(),
            head.len() + 4000
        )
    } else {
        format!(
            "elided lines {}-{}; More: siso-spill show {} --lines {}:{} | --grep PAT",
            a,
            b,
            handle,
            a,
            b.min(a + 80)
        )
    };
    let mark = format!(
        "[siso-spill {} {}{} B {} lines; {}; exact bytes: siso-spill cat {}]\n",
        handle,
        lab,
        comma_u64(size),
        comma_u64(total_lines),
        where_str,
        handle
    );
    if !head.is_empty() && !head.ends_with(b"\n") {
        head.push(b'\n');
    }
    let mut view = Vec::with_capacity(head.len() + mark.len() + tail.len());
    view.extend_from_slice(&head);
    view.extend_from_slice(mark.as_bytes());
    view.extend_from_slice(&tail);
    Ok(view)
}

fn is_executable(path: &str) -> bool {
    let p = Path::new(path);
    if !p.is_absolute() {
        return false;
    }
    let meta = match fs::metadata(p) {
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

fn user_shell() -> String {
    for key in ["SISO_SPILL_SHELL", "SHELL"] {
        if let Ok(sh) = env::var(key) {
            if is_executable(&sh) {
                return sh;
            }
        }
    }
    "/bin/sh".to_string()
}

fn status_to_rc(status: process::ExitStatus) -> i32 {
    if let Some(code) = status.code() {
        return code;
    }
    #[cfg(unix)]
    if let Some(sig) = status.signal() {
        return 128 + sig;
    }
    1
}

fn write_all_ignore_broken_pipe(w: &mut dyn Write, data: &[u8]) -> io::Result<()> {
    match w.write_all(data) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::BrokenPipe => Ok(()),
        Err(e) => Err(e),
    }
}

fn copy_file_to_stdout(f: &mut File) -> io::Result<()> {
    let stdout = io::stdout();
    let mut out = stdout.lock();
    let mut buf = vec![0u8; CHUNK];
    loop {
        let n = f.read(&mut buf)?;
        if n == 0 {
            break;
        }
        write_all_ignore_broken_pipe(&mut out, &buf[..n])?;
    }
    let _ = out.flush();
    Ok(())
}

// ============================================================================
// Subcommands: run, show, cat, path, gc, stats, measure
// ============================================================================

fn do_run(sh_cmd: Option<String>, argv_cmd: Vec<String>, cap: usize, label: String) -> i32 {
    let (prog, prog_args): (String, Vec<String>) = match sh_cmd {
        Some(cmd) => (user_shell(), vec!["-c".to_string(), cmd]),
        None => (argv_cmd[0].clone(), argv_cmd[1..].to_vec()),
    };

    let d = store_dir();
    let (mut tmp_file, tmp_path) = match create_store_dir(&d).and_then(|_| create_temp_blob(&d)) {
        Ok(pair) => pair,
        Err(e) => {
            let _ = writeln!(
                io::stderr(),
                "siso-spill: store unavailable ({:?}); output not capped",
                e.kind()
            );
            return match Command::new(&prog).args(&prog_args).status() {
                Ok(st) => status_to_rc(st),
                Err(_) => 127,
            };
        }
    };

    let stdout_file = match tmp_file.try_clone() {
        Ok(f) => f,
        Err(_) => {
            let _ = fs::remove_file(&tmp_path);
            return match Command::new(&prog).args(&prog_args).status() {
                Ok(st) => status_to_rc(st),
                Err(_) => 127,
            };
        }
    };

    let (rc, errb) = match Command::new(&prog)
        .args(&prog_args)
        .stdout(Stdio::from(stdout_file))
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(mut child) => {
            let mut err_buf = Vec::new();
            if let Some(mut se) = child.stderr.take() {
                let _ = se.read_to_end(&mut err_buf);
            }
            let code = match child.wait() {
                Ok(st) => status_to_rc(st),
                Err(_) => 127,
            };
            (code, err_buf)
        }
        Err(e) => (
            127,
            format!("siso-spill: {:?}: {}\n", e.kind(), prog).into_bytes(),
        ),
    };

    let size = tmp_file.seek(SeekFrom::End(0)).unwrap_or(0);
    let _ = tmp_file.seek(SeekFrom::Start(0));
    let spilled = rc == 0 && size > cap as u64;

    if !spilled {
        let _ = copy_file_to_stdout(&mut tmp_file);
        drop(tmp_file);
        let _ = fs::remove_file(&tmp_path);
        let ev = if rc != 0 { "fail" } else { "pass" };
        meter_line(&format!(
            "\"ev\":\"{}\",\"label\":{},\"bytes\":{}",
            ev,
            json_escape(&label),
            size
        ));
    } else {
        let mut hasher = Sha256::new();
        let mut buf = vec![0u8; CHUNK];
        loop {
            match tmp_file.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => hasher.update(&buf[..n]),
                Err(_) => break,
            }
        }
        let digest = hasher.finalize_hex();
        drop(tmp_file);

        let budget = store_budget();
        let mut store_ok = Ok(());
        if size.saturating_add(store_bytes(&d)) > budget {
            gc(0.5);
        }
        if size.saturating_add(store_bytes(&d)) > budget {
            store_ok = Err(io::Error::other("store budget"));
        }

        let res = store_ok.and_then(|()| {
            let handle = put_file(&tmp_path, &digest)?;
            let view = render_blob(&d.join(&handle), size, cap, &handle, &label)?;
            Ok((handle, view))
        });

        match res {
            Ok((handle, view)) => {
                let stdout = io::stdout();
                let mut out = stdout.lock();
                let _ = write_all_ignore_broken_pipe(&mut out, &view);
                let _ = out.flush();
                meter_line(&format!(
                    "\"ev\":\"spill\",\"label\":{},\"bytes\":{},\"shown\":{},\"h\":\"{}\"",
                    json_escape(&label),
                    size,
                    view.len(),
                    handle
                ));
            }
            Err(e) => {
                let _ = writeln!(
                    io::stderr(),
                    "siso-spill: store unavailable ({}); printing full output",
                    e
                );
                if let Ok(mut f) = File::open(&tmp_path) {
                    let _ = copy_file_to_stdout(&mut f);
                }
                let _ = fs::remove_file(&tmp_path);
                meter_line(&format!(
                    "\"ev\":\"pass\",\"label\":{},\"bytes\":{}",
                    json_escape(&label),
                    size
                ));
            }
        }
    }

    if !errb.is_empty() {
        let stderr = io::stderr();
        let mut err = stderr.lock();
        let _ = write_all_ignore_broken_pipe(&mut err, &errb);
        let _ = err.flush();
    }
    if tmp_path.exists() {
        let _ = fs::remove_file(&tmp_path);
    }
    rc
}

fn verified_bytes(path: &Path) -> Result<Vec<u8>, String> {
    let data = fs::read(path).map_err(|e| e.to_string())?;
    let base = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("");
    let digest = sha256_bytes_hex(&data);
    if !digest.starts_with(base) {
        return Err(
            "blob no longer matches its handle (modified on disk); re-run the command".to_string(),
        );
    }
    Ok(data)
}

fn parse_int(v: Option<&str>, what: &str) -> Result<isize, String> {
    v.and_then(|s| s.parse::<isize>().ok())
        .ok_or_else(|| format!("siso-spill: {} needs an integer", what))
}

fn parse_pair(v: Option<&str>, what: &str) -> Result<(isize, isize), String> {
    let s = v.ok_or_else(|| format!("siso-spill: {} needs A:B", what))?;
    let mut parts = s.split(':');
    let a = parts.next();
    let b = parts.next();
    if parts.next().is_some() {
        return Err(format!("siso-spill: {} needs A:B", what));
    }
    match (
        a.and_then(|x| x.parse::<isize>().ok()),
        b.and_then(|x| x.parse::<isize>().ok()),
    ) {
        (Some(x), Some(y)) => Ok((x, y)),
        _ => Err(format!("siso-spill: {} needs A:B", what)),
    }
}

fn cmd_run(argv: &[String]) -> i32 {
    let env_cap = env::var("SISO_SPILL_CAP").unwrap_or_else(|_| DEFAULT_CAP.to_string());
    let mut cap = match parse_int(Some(&env_cap), "SISO_SPILL_CAP") {
        Ok(v) => v,
        Err(msg) => {
            eprintln!("{}", msg);
            return 1;
        }
    };
    let mut label = String::new();
    let mut sh: Option<String> = None;
    let mut args: Vec<String> = Vec::new();
    let mut i = 0;
    while i < argv.len() {
        let a = argv[i].as_str();
        if matches!(a, "--cap" | "--label" | "--sh") && i + 1 >= argv.len() {
            eprintln!("siso-spill run: {} needs a value", a);
            return EXIT_USAGE;
        }
        match a {
            "--cap" => {
                cap = match parse_int(Some(&argv[i + 1]), "--cap") {
                    Ok(v) => v,
                    Err(msg) => {
                        eprintln!("{}", msg);
                        return 1;
                    }
                };
                i += 2;
            }
            "--label" => {
                label = sanitize_label(&argv[i + 1]);
                i += 2;
            }
            "--sh" => {
                sh = Some(argv[i + 1].clone());
                i += 2;
            }
            "--" => {
                args = argv[i + 1..].to_vec();
                break;
            }
            _ => {
                eprintln!("siso-spill run: unknown option {}", a);
                return EXIT_USAGE;
            }
        }
    }
    if sh.is_none() == args.is_empty() || (sh.is_some() && !args.is_empty()) {
        eprintln!("siso-spill run: give exactly one of --sh 'CMD' or -- ARGV");
        return EXIT_USAGE;
    }
    let eff_cap = (cap.max(MIN_CAP as isize)) as usize;
    do_run(sh, args, eff_cap, label)
}

fn cmd_show(argv: &[String]) -> i32 {
    if argv.is_empty() {
        eprintln!("siso-spill show HANDLE [--lines A:B | --grep PAT [-C N]] [--cap N]");
        return EXIT_USAGE;
    }
    let handle = &argv[0];
    let rest = &argv[1..];
    let mut cap = DEFAULT_CAP;
    let mut rng: Option<(isize, isize)> = None;
    let mut pat: Option<Regex> = None;
    let mut ctx: isize = 0;
    let mut i = 0;
    while i < rest.len() {
        let a = rest[i].as_str();
        let v = rest.get(i + 1).map(|s| s.as_str());
        match a {
            "--lines" => match parse_pair(v, "--lines") {
                Ok(p) => rng = Some(p),
                Err(msg) => {
                    eprintln!("{}", msg);
                    return 1;
                }
            },
            "--grep" => match Regex::compile(v.unwrap_or("")) {
                Ok(re) => pat = Some(re),
                Err(e) => {
                    eprintln!("siso-spill: bad --grep pattern ({})", e);
                    return 1;
                }
            },
            "-C" => match parse_int(v, "-C") {
                Ok(c) => ctx = c,
                Err(msg) => {
                    eprintln!("{}", msg);
                    return 1;
                }
            },
            "--cap" => match parse_int(v, "--cap") {
                Ok(c) => cap = (c.max(MIN_CAP as isize)) as usize,
                Err(msg) => {
                    eprintln!("{}", msg);
                    return 1;
                }
            },
            _ => {
                eprintln!("siso-spill show: unknown option {}", a);
                return EXIT_USAGE;
            }
        }
        i += 2;
    }

    let path = match resolve_handle(handle) {
        Ok(p) => p,
        Err(e) => {
            eprintln!("siso-spill: {}", e);
            return EXIT_USAGE;
        }
    };
    let data = match verified_bytes(&path) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("siso-spill: {}", e);
            return EXIT_USAGE;
        }
    };
    let text = String::from_utf8_lossy(&data);
    let mut lines: Vec<&str> = text.split('\n').collect();
    if lines.last() == Some(&"") {
        lines.pop();
    }
    let n_lines = lines.len();
    let sel: Vec<usize> = if let Some((a, b)) = rng {
        let lo = a.max(1) as usize;
        let hi = (b.min(n_lines as isize)).max(0) as usize;
        if lo <= hi { (lo..=hi).collect() } else { Vec::new() }
    } else if let Some(re) = pat {
        let mut set = BTreeSet::new();
        for (idx, ln) in lines.iter().enumerate() {
            if re.is_match(ln) {
                let n = (idx + 1) as isize;
                let lo = (n - ctx).max(1) as usize;
                let hi = (n + ctx).min(n_lines as isize).max(0) as usize;
                for m in lo..=hi {
                    set.insert(m);
                }
            }
        }
        set.into_iter().collect()
    } else {
        (1..=n_lines).collect()
    };

    let base = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
    let mut out_str = String::new();
    let mut used = 0usize;
    for n in sel {
        let s = format!("{}:{}\n", n, lines[n - 1]);
        let slen = s.chars().count();
        if used + slen > cap {
            out_str.push_str(&format!(
                "[siso-spill show: cap {} reached at line {}; narrow with --lines {}:{} or get exact bytes with siso-spill cat {}]\n",
                cap,
                n,
                n,
                n + 80,
                base
            ));
            break;
        }
        out_str.push_str(&s);
        used += slen;
    }

    let stdout = io::stdout();
    let mut out = stdout.lock();
    let _ = write_all_ignore_broken_pipe(&mut out, out_str.as_bytes());
    let _ = out.flush();
    meter_line(&format!(
        "\"ev\":\"fetch\",\"how\":\"show\",\"h\":\"{}\",\"bytes\":{}",
        base, used
    ));
    0
}

fn cmd_cat(argv: &[String]) -> i32 {
    if argv.is_empty() {
        eprintln!("siso-spill cat HANDLE [--bytes A:B]");
        return EXIT_USAGE;
    }
    let mut brange: Option<(isize, isize)> = None;
    if argv.get(1).map(|s| s.as_str()) == Some("--bytes") {
        match parse_pair(argv.get(2).map(|s| s.as_str()), "--bytes") {
            Ok(p) => brange = Some(p),
            Err(msg) => {
                eprintln!("{}", msg);
                return 1;
            }
        }
    } else if argv.len() > 1 {
        eprintln!("siso-spill cat: unknown option {}", argv[1]);
        return EXIT_USAGE;
    }

    let path = match resolve_handle(&argv[0]) {
        Ok(p) => p,
        Err(e) => {
            eprintln!("siso-spill: {}", e);
            return EXIT_USAGE;
        }
    };
    let data = match verified_bytes(&path) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("siso-spill: {}", e);
            return EXIT_USAGE;
        }
    };
    let slice: &[u8] = if let Some((a, b)) = brange {
        let lo = (a.max(0) as usize).min(data.len());
        let hi = (b.max(0) as usize).min(data.len());
        if lo < hi { &data[lo..hi] } else { &[] }
    } else {
        &data[..]
    };
    let stdout = io::stdout();
    let mut out = stdout.lock();
    let _ = write_all_ignore_broken_pipe(&mut out, slice);
    let _ = out.flush();
    let base = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
    meter_line(&format!(
        "\"ev\":\"fetch\",\"how\":\"cat\",\"h\":\"{}\",\"bytes\":{}",
        base,
        slice.len()
    ));
    0
}

fn cmd_path(argv: &[String]) -> i32 {
    let h = argv.first().map(|s| s.as_str()).unwrap_or("");
    match resolve_handle(h) {
        Ok(p) => {
            println!("{}", p.display());
            0
        }
        Err(e) => {
            eprintln!("siso-spill: {}", e);
            EXIT_USAGE
        }
    }
}

fn cmd_gc(argv: &[String]) -> i32 {
    let mut age = TTL_H;
    if let Some(idx) = argv.iter().position(|a| a == "--max-age-h") {
        match argv.get(idx + 1).and_then(|s| s.parse::<f64>().ok()) {
            Some(v) => age = v,
            None => {
                eprintln!("siso-spill: --max-age-h needs a number");
                return 1;
            }
        }
    }
    println!("siso-spill gc: removed {}", gc(age));
    0
}

// Minimal JSON object field extractor for flat .meter.jsonl lines
fn parse_flat_json_obj(line: &str) -> Option<BTreeMap<String, String>> {
    let s = line.trim();
    if !s.starts_with('{') || !s.ends_with('}') {
        return None;
    }
    let bytes = s.as_bytes();
    let mut i = 1;
    let n = bytes.len() - 1;
    let mut map = BTreeMap::new();
    while i < n {
        while i < n && matches!(bytes[i], b' ' | b'\t' | b'\r' | b'\n' | b',') {
            i += 1;
        }
        if i >= n {
            break;
        }
        if bytes[i] != b'"' {
            return None;
        }
        i += 1;
        let k0 = i;
        while i < n && bytes[i] != b'"' {
            if bytes[i] == b'\\' {
                i += 2;
            } else {
                i += 1;
            }
        }
        if i >= n {
            return None;
        }
        let key = &s[k0..i];
        i += 1;
        while i < n && matches!(bytes[i], b' ' | b'\t') {
            i += 1;
        }
        if i >= n || bytes[i] != b':' {
            return None;
        }
        i += 1;
        while i < n && matches!(bytes[i], b' ' | b'\t') {
            i += 1;
        }
        if i >= n {
            return None;
        }
        let val = if bytes[i] == b'"' {
            i += 1;
            let mut v = String::new();
            while i < n && bytes[i] != b'"' {
                if bytes[i] == b'\\' && i + 1 < n {
                    i += 1;
                }
                v.push(bytes[i] as char);
                i += 1;
            }
            if i >= n {
                return None;
            }
            i += 1;
            v
        } else {
            let v0 = i;
            while i < n && !matches!(bytes[i], b',' | b'}' | b' ' | b'\t') {
                i += 1;
            }
            s[v0..i].to_string()
        };
        map.insert(key.to_string(), val);
    }
    Some(map)
}

fn format_rate(v: f64) -> String {
    let rounded = (v * 1000.0).round() / 1000.0;
    let s = format!("{:.3}", rounded);
    let trimmed = s.trim_end_matches('0');
    if trimmed.ends_with('.') {
        format!("{}0", trimmed)
    } else {
        trimmed.to_string()
    }
}

fn cmd_stats(argv: &[String]) -> i32 {
    let p = store_dir().join(".meter.jsonl");
    let mut ev_pass = 0u64;
    let mut ev_fail = 0u64;
    let mut ev_spill = 0u64;
    let mut ev_fetch = 0u64;
    let mut before = 0u64;
    let mut after = 0u64;
    let mut spilled = BTreeSet::new();
    let mut fetched = BTreeSet::new();
    let mut by_label: BTreeMap<String, (u64, u64, u64)> = BTreeMap::new();

    if let Ok(content) = fs::read_to_string(&p) {
        for line in content.lines() {
            let obj = match parse_flat_json_obj(line) {
                Some(m) => m,
                None => continue,
            };
            let ev = match obj.get("ev").map(|s| s.as_str()) {
                Some(k) => k,
                None => continue,
            };
            let b: u64 = obj.get("bytes").and_then(|s| s.parse().ok()).unwrap_or(0);
            match ev {
                "pass" => {
                    ev_pass += 1;
                    before += b;
                    after += b;
                }
                "fail" => {
                    ev_fail += 1;
                    before += b;
                    after += b;
                }
                "spill" => {
                    ev_spill += 1;
                    let shown: u64 = obj.get("shown").and_then(|s| s.parse().ok()).unwrap_or(0);
                    before += b;
                    after += shown;
                    if let Some(h) = obj.get("h") {
                        spilled.insert(h.clone());
                    }
                    let lab = obj
                        .get("label")
                        .filter(|s| !s.is_empty())
                        .cloned()
                        .unwrap_or_else(|| "-".to_string());
                    let ent = by_label.entry(lab).or_insert((0, 0, 0));
                    ent.0 += 1;
                    ent.1 += b;
                    ent.2 += shown;
                }
                "fetch" => {
                    ev_fetch += 1;
                    if let Some(h) = obj.get("h") {
                        fetched.insert(h.clone());
                    }
                }
                _ => {}
            }
        }
    }

    let runs = ev_pass + ev_fail + ev_spill;
    let handles_spilled = spilled.len();
    let handles_refetched = fetched.intersection(&spilled).count();
    let rate_opt = if handles_spilled > 0 {
        Some(handles_refetched as f64 / handles_spilled as f64)
    } else {
        None
    };

    if argv.iter().any(|a| a == "--json") {
        let rate_json = match rate_opt {
            Some(r) => format_rate(r),
            None => "null".to_string(),
        };
        let mut bl = String::from("{");
        for (idx, (k, (sp, by, sh))) in by_label.iter().enumerate() {
            if idx > 0 {
                bl.push(',');
            }
            bl.push_str(&format!(
                "{}:{{\"spills\":{},\"bytes\":{},\"shown\":{}}}",
                json_escape(k),
                sp,
                by,
                sh
            ));
        }
        bl.push('}');
        println!(
            "{{\"schema\":\"siso-spill-stats/1\",\"runs\":{},\"spills\":{},\"failures_passed_through\":{},\"fetch_calls\":{},\"handles_spilled\":{},\"handles_refetched\":{},\"refetch_rate\":{},\"bytes_before\":{},\"bytes_after\":{},\"est_tokens_before\":{},\"est_tokens_after\":{},\"token_note\":\"ESTIMATE at 4 bytes/token\",\"by_label\":{}}}",
            runs,
            ev_spill,
            ev_fail,
            ev_fetch,
            handles_spilled,
            handles_refetched,
            rate_json,
            before,
            after,
            before / 4,
            after / 4,
            bl
        );
        return 0;
    }

    let rate_str = match rate_opt {
        Some(r) => format_rate(r),
        None => "unknown (no spills yet)".to_string(),
    };
    println!(
        "siso-spill: {} runs, {} spilled, {} failures passed through; re-fetch {}/{} handles = {}",
        runs, ev_spill, ev_fail, handles_refetched, handles_spilled, rate_str
    );
    println!(
        "bytes {} -> {}; est. tokens {} -> {} (ESTIMATE, 4 B/token)",
        comma_u64(before),
        comma_u64(after),
        comma_u64(before / 4),
        comma_u64(after / 4)
    );
    0
}

fn cmd_measure(argv: &[String]) -> i32 {
    // Delegate offline analytics subcommand to the Python implementation
    if let Ok(self_script) = env::var("SISO_SPILL_SELF") {
        if !self_script.is_empty() {
            let mut c = Command::new("python3");
            c.arg("-S").arg(&self_script).arg("measure").args(argv);
            if let Ok(st) = c.status() {
                return status_to_rc(st);
            }
        }
    }
    if let Ok(home) = env::var("HOME") {
        for cand in [
            PathBuf::from(&home).join("Projects/siso-os/bin/siso-spill"),
            PathBuf::from(&home).join("Projects/siso-omarchy/bin/siso-spill"),
            PathBuf::from(&home).join(".local/bin/siso-spill"),
        ] {
            if cand.is_file() {
                let mut c = Command::new("python3");
                c.arg("-S").arg(&cand).arg("measure").args(argv);
                if let Ok(st) = c.status() {
                    return status_to_rc(st);
                }
            }
        }
    }
    eprintln!("siso-spill measure: Python fallback not found (set SISO_NATIVE_DISABLE=1)");
    1
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || matches!(args[0].as_str(), "-h" | "--help") {
        println!("{}", DOC);
        process::exit(0);
    }
    if args[0] == "--version" {
        println!("{}", VERSION);
        process::exit(0);
    }
    let code = match args[0].as_str() {
        "run" => cmd_run(&args[1..]),
        "show" => cmd_show(&args[1..]),
        "cat" => cmd_cat(&args[1..]),
        "path" => cmd_path(&args[1..]),
        "gc" => cmd_gc(&args[1..]),
        "stats" => cmd_stats(&args[1..]),
        "measure" => cmd_measure(&args[1..]),
        other => {
            eprintln!("siso-spill: unknown command '{}'\n{}", other, USAGE_SHORT);
            EXIT_USAGE
        }
    };
    process::exit(code);
}
