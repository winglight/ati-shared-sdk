mod indicators;
mod plan;
mod recorded;
mod replay;
mod source;

use std::{
    env, fs,
    io::{self, BufWriter, Write},
    path::PathBuf,
    process::ExitCode,
};

use plan::{Manifest, Task};
use serde::Serialize;
use sha2::{Digest, Sha256};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

fn invalid(message: impl Into<String>) -> Box<dyn std::error::Error> {
    io::Error::new(io::ErrorKind::InvalidData, message.into()).into()
}

fn json_line(output: &mut impl Write, value: impl Serialize) -> Result<()> {
    serde_json::to_writer(&mut *output, &value)?;
    output.write_all(b"\n")?;
    Ok(())
}

fn run() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if let [command, output] = args.as_slice()
        && command == "historical-studio"
    {
        return recorded::run_historical(&PathBuf::from(output), io::stdin().lock());
    }
    if let [command, fixture, output, mode, scope, detail @ ..] = args.as_slice()
        && command == "bbe75-studio"
    {
        let task = Task::parse(
            mode.to_str()
                .ok_or_else(|| invalid("invalid Studio task"))?,
        )?;
        let smoke = match scope.to_str() {
            Some("smoke") => true,
            Some("long") => false,
            _ => return Err(invalid("expected smoke or long scope")),
        };
        let report_only = match detail {
            [] => false,
            [option] if option == "--report-only" => true,
            _ => return Err(invalid("expected optional --report-only")),
        };
        return recorded::run_studio(
            &PathBuf::from(fixture),
            &PathBuf::from(output),
            task,
            smoke,
            report_only,
        );
    }
    if let [command, fixture, output, scope] = args.as_slice()
        && command == "bbe75-features"
    {
        let smoke = match scope.to_str() {
            Some("smoke") => true,
            Some("long") => false,
            _ => return Err(invalid("expected smoke or long scope")),
        };
        return recorded::run(&PathBuf::from(fixture), &PathBuf::from(output), smoke);
    }
    let [fixture, output, mode] = args.as_slice() else {
        return Err(invalid(
            "usage: ati-replay-prototype FIXTURE OUTPUT backtest|simulation",
        ));
    };
    let task = Task::parse(
        mode.to_str()
            .ok_or_else(|| invalid("invalid task argument"))?,
    )?;
    let fixture = PathBuf::from(fixture);
    let output = PathBuf::from(output);
    let manifest_bytes = fs::read(fixture.join("manifest.json"))?;
    let manifest: Manifest = serde_json::from_slice(&manifest_bytes)?;
    let plan = manifest.compile(task)?;
    let mut bars = source::Source::open(&fixture.join("bars.arrow"), &manifest)?;
    fs::create_dir(&output)?;
    let mut events = BufWriter::new(fs::File::create_new(output.join("events.jsonl"))?);
    let mut state = replay::Replay::new(&plan, &mut events);
    let mut last_bar = None;
    while let Some(batch) = bars.next_batch()? {
        for bar in batch.iter() {
            let bar = bar?;
            state.step(bar, manifest.bar_seconds)?;
            last_bar = Some(bar);
        }
    }
    let report = state.finish(
        last_bar.ok_or_else(|| invalid("empty replay"))?,
        &manifest,
        task,
        format!("{:x}", Sha256::digest(&manifest_bytes)),
    )?;
    events.flush()?;
    let mut result = BufWriter::new(fs::File::create_new(output.join("report.json"))?);
    json_line(&mut result, report)?;
    result.flush()?;
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
