// We need this feature as it changes `dylib` linking behavior and allows us to link to `rustc_driver`.
#![feature(rustc_private)]

extern crate rustc_driver;

use std::process::ExitCode;

// Override the C allocator in the same way that the `rustc` binary would do.
rustc_driver::override_c_allocator_in_binary!();

fn main() -> ExitCode {
    // The documentation tool already links the pinned compiler driver. Run
    // Rustdoc's compile-fail validation in a separate process of this tool.
    let validate = std::env::args_os().next().is_some_and(|path| {
        std::path::Path::new(&path).file_name()
            == Some(std::ffi::OsStr::new("lustr-rustdoc-compile-fail"))
    });
    if validate { rustc_driver::main() } else { rustdoc::main() }
}
