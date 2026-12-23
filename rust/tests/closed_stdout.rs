//! A reader that goes away must not abort the walker. The release profile
//! aborts on panic and `println!` panics when stdout is closed, so the process
//! and its exit status are the subject here.

use std::process::{Command, Stdio};

#[test]
fn closed_stdout_exits_cleanly() {
    let (reader, writer) = std::io::pipe().expect("create pipe");
    drop(reader);
    let output = Command::new(env!("CARGO_BIN_EXE_walker"))
        .arg("--version")
        .stdout(Stdio::from(writer))
        .stderr(Stdio::piped())
        .output()
        .expect("run walker");
    assert!(
        output.status.success(),
        "exit {:?}: {}",
        output.status.code(),
        String::from_utf8_lossy(&output.stderr)
    );
}
