//! State files, locks and decisions. Nothing here starts a process: one that is just forking shares our locks.
mod admission;
mod disk;
mod laptop;
#[path = "../support.rs"]
mod support;
