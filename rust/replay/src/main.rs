mod backtest_analysis;
mod formula;
mod indicators;
mod plan;
mod recorded;
mod replay;
mod simulation_stress;
mod source;
mod workflow;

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

#[cfg(unix)]
fn process_cpu_seconds() -> Result<f64> {
    let mut usage = std::mem::MaybeUninit::<libc::rusage>::uninit();
    // getrusage initializes the supplied structure on success.
    if unsafe { libc::getrusage(libc::RUSAGE_SELF, usage.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error().into());
    }
    let usage = unsafe { usage.assume_init() };
    let seconds = |clock: libc::timeval| clock.tv_sec as f64 + clock.tv_usec as f64 / 1_000_000.0;
    Ok(seconds(usage.ru_utime) + seconds(usage.ru_stime))
}

fn analysis_receipt(result: Result<()>) -> Result<()> {
    #[cfg(unix)]
    if let Ok(seconds) = process_cpu_seconds() {
        eprintln!("CPU_SECONDS {seconds:.6}");
    }
    result
}

fn run() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    #[cfg(unix)]
    if let [command, job, socket, output] = args.as_slice()
        && command == "historical-studio-local-redis"
    {
        return recorded::run_historical_local_redis(&PathBuf::from(job), &PathBuf::from(socket), &PathBuf::from(output));
    }
    if let [command] = args.as_slice() {
        #[cfg(unix)]
        if command == "historical-studio-source-order" {
            let order = recorded::historical_source_order(io::stdin().lock())?;
            return json_line(&mut io::stdout().lock(), order);
        }
        if command == "historical-studio-version" {
            println!("{}", recorded::HISTORICAL_PLAN_VERSION);
            return Ok(());
        }
        #[cfg(feature = "studio-script")]
        if command == "historical-studio-prepare-script-cache" {
            return recorded::prepare_script_cache();
        }
        if command == "historical-studio-check" {
            return recorded::check_historical(io::stdin().lock());
        }
        if command == "historical-studio-local-candidate-report-check" {
            return recorded::check_local_candidate_report(io::stdin().lock());
        }
        if command == "historical-studio-local-ml-check" {
            return recorded::check_local_model(io::stdin().lock());
        }
        if command == "historical-studio-local-ml-projection" {
            return recorded::run_ml_projection(io::stdin().lock(), io::stdout().lock());
        }
        if command == "historical-studio-simulation-stress" {
            return analysis_receipt(simulation_stress::run(io::stdin().lock(), BufWriter::new(io::stdout().lock())));
        }
        if command == "historical-studio-backtest-analysis" {
            return analysis_receipt(backtest_analysis::run(io::stdin().lock(), BufWriter::new(io::stdout().lock())));
        }
    }
    if let [command, output] = args.as_slice()
        && (command == "historical-studio-local-ml-replay" || command == "historical-studio-local-ml-candidate-execution")
    {
        let result = recorded::run_local_ml_replay(&PathBuf::from(output), io::stdin().lock(),
            command == "historical-studio-local-ml-candidate-execution");
        #[cfg(unix)]
        if let Ok(seconds) = process_cpu_seconds() {
            println!("CPU_SECONDS {seconds:.6}");
        }
        return result;
    }
    if let [command, output] = args.as_slice()
        && command == "historical-studio-local-candidate-report"
    {
        let result = recorded::run_local_candidate_report(&PathBuf::from(output), io::stdin().lock());
        #[cfg(unix)]
        if let Ok(seconds) = process_cpu_seconds() {
            println!("CPU_SECONDS {seconds:.6}");
        }
        return result;
    }
    if let [command, output] = args.as_slice()
        && command == "historical-studio-local-candidate-ledger"
    {
        return recorded::run_local_candidate_ledger(&PathBuf::from(output), io::stdin().lock());
    }
    if let [command, output] = args.as_slice()
        && command == "historical-studio"
    {
        let result = recorded::run_historical(&PathBuf::from(output), io::stdin().lock());
        #[cfg(unix)]
        if let Ok(seconds) = process_cpu_seconds() {
            println!("CPU_SECONDS {seconds:.6}");
        }
        return result;
    }
    #[cfg(unix)]
    if let [command, output] = args.as_slice()
        && command == "historical-studio-arrow"
    {
        let result = recorded::run_historical_arrow(&PathBuf::from(output), io::stdin().lock());
        if let Ok(seconds) = process_cpu_seconds() {
            println!("CPU_SECONDS {seconds:.6}");
        }
        return result;
    }
    if let [command, manifest, output] = args.as_slice()
        && command == "prepared-portfolio"
    {
        return recorded::run_portfolio(&PathBuf::from(manifest), &PathBuf::from(output));
    }
    if let [command, output] = args.as_slice()
        && command == "prepared-portfolio-stream"
    {
        let result = recorded::run_portfolio_stream(&PathBuf::from(output), io::stdin().lock());
        #[cfg(unix)]
        if let Ok(seconds) = process_cpu_seconds() {
            println!("CPU_SECONDS {seconds:.6}");
        }
        return result;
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
    if let [command, fixture, workflow, plan, output, detail @ ..] = args.as_slice()
        && command == "single-clock-studio"
    {
        let report_only = match detail {
            [] => false,
            [option] if option == "--report-only" => true,
            _ => return Err(invalid("expected optional --report-only")),
        };
        return recorded::run_single_clock_studio(
            &PathBuf::from(fixture), &PathBuf::from(workflow), &PathBuf::from(plan),
            &PathBuf::from(output), report_only,
        );
    }
    if let [command, fixture, workflow, output, mode @ ..] = args.as_slice()
        && command == "historical-studio-signal-trace"
    {
        let mode = match mode {
            [] => None,
            [mode, run_id] if mode == "backtest" => {
                let run_id = run_id.to_str().ok_or_else(|| invalid("invalid backtest run identity"))?;
                Some(recorded::SignalTraceTask::Backtest { run_id })
            }
            [mode, start] if mode == "simulation" => {
                let start = start.to_str().ok_or_else(|| invalid("invalid simulation input start"))?;
                Some(recorded::SignalTraceTask::Simulation { input_start: Some(start.parse()?) })
            }
            _ => return Err(invalid("expected backtest RUN_ID or simulation INPUT_START_EPOCH")),
        };
        return recorded::run_single_clock_signals(
            &PathBuf::from(fixture), &PathBuf::from(workflow), &PathBuf::from(output), mode,
        );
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
