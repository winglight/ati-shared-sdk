use std::path::Path;

use serde_json::{Value, json};
use wasmtime::{
    Cache, Config, Engine, Instance, Linker, Memory, Module, OptLevel, Store, StoreLimits,
    StoreLimitsBuilder, TypedFunc,
};
use wasmtime_wasi::{DirPerms, FilePerms, WasiCtxBuilder, preview1::{WasiP1Ctx, add_to_linker_sync}};

use crate::{Result, invalid};

const MAX_MESSAGE_BYTES: usize = 64 * 1024 * 1024;
const INITIALIZATION_FUEL: u64 = 2_000_000_000;
const FIRST_EVALUATION_FUEL: u64 = 500_000_000;
const EVALUATION_FUEL: u64 = 20_000_000;
const FUEL_PER_VECTOR_ROW: u64 = 4_000_000;
const MAX_VECTOR_FUEL: u64 = 32_000_000_000;
const STACK_BYTES: usize = 2 * 1024 * 1024;
const GUEST_MEMORY_BYTES: usize = 512 * 1024 * 1024;
const MODULE_NAME: &str = "ati-studio-script-vm.wasm";
const CACHE_CONFIG: &str = "ati-studio-script-cache.toml";

pub(crate) fn prepare_cache() -> Result<()> {
    let module_path = std::env::current_exe()?.with_file_name(MODULE_NAME);
    if !module_path.with_file_name(CACHE_CONFIG).is_file() {
        return Err(invalid("coded_signal_cache_configuration_missing"));
    }
    let mut vm = ScriptVm::new(&module_path)?;
    let config = json!({"sourceCode": "def generate_signal(inputs, config, helpers):\n    return {'action': 'HOLD'}"});
    vm.compile_program(&config)?;
    vm.rows(json!({}), "$", false, None)?;
    Ok(())
}

struct Sandbox {
    wasi: WasiP1Ctx,
    limits: StoreLimits,
}

pub(super) struct ScriptVm {
    store: Store<Sandbox>,
    memory: Memory,
    input: TypedFunc<u32, u32>,
    compile: TypedFunc<(), u64>,
    evaluate: TypedFunc<(), u64>,
    first_evaluation: bool,
}

impl ScriptVm {
    pub(super) fn install(config: &Value) -> Result<Self> {
        let module_path = std::env::current_exe()?.with_file_name(MODULE_NAME);
        let mut vm = Self::new(&module_path)?;
        vm.compile_program(config)?;
        Ok(vm)
    }

    fn compile_program(&mut self, config: &Value) -> Result<()> {
        let receipt = self.exchange(self.compile.clone(), config, INITIALIZATION_FUEL, "compile")?;
        if receipt["ready"] != true {
            return Err(invalid("coded_signal_compile_receipt_invalid"));
        }
        Ok(())
    }

    fn new(module_path: &Path) -> Result<Self> {
        let mut settings = Config::new();
        settings.consume_fuel(true);
        settings.max_wasm_stack(STACK_BYTES);
        settings.cranelift_opt_level(OptLevel::None);
        let cache_config = module_path.with_file_name(CACHE_CONFIG);
        if cache_config.is_file() {
            // Cache the installed VM module. Strategy source is still compiled
            // inside the bounded guest for each historical task.
            settings.cache(Some(Cache::from_file(Some(&cache_config))?));
        }
        let engine = Engine::new(&settings)?;
        let module = Module::from_file(&engine, module_path)?;
        let mut linker = Linker::new(&engine);
        add_to_linker_sync(&mut linker, |sandbox: &mut Sandbox| &mut sandbox.wasi)?;
        let mut wasi = WasiCtxBuilder::new();
        // User code receives no ambient directories, environment or network.
        // ZoneInfo reads only the platform's IANA database.
        let zoneinfo = Path::new("/usr/share/zoneinfo");
        if zoneinfo.is_dir() {
            wasi.env("PYTHONTZPATH", "/zoneinfo");
            wasi.preopened_dir(zoneinfo, "/zoneinfo", DirPerms::READ, FilePerms::READ)?;
        }
        let limits = StoreLimitsBuilder::new().memory_size(GUEST_MEMORY_BYTES)
            .instances(1).memories(1).tables(1).build();
        let mut store = Store::new(&engine, Sandbox { wasi: wasi.build_p1(), limits });
        store.limiter(|sandbox| &mut sandbox.limits);
        store.set_fuel(INITIALIZATION_FUEL)?;
        let instance: Instance = linker.instantiate(&mut store, &module)?;
        instance.get_typed_func::<(), ()>(&mut store, "_start")?.call(&mut store, ())?;
        let memory = instance.get_memory(&mut store, "memory").ok_or_else(|| invalid("coded_signal_memory_export_missing"))?;
        let input = instance.get_typed_func(&mut store, "ati_input")?;
        let compile = instance.get_typed_func(&mut store, "ati_compile")?;
        let evaluate = instance.get_typed_func(&mut store, "ati_evaluate")?;
        Ok(Self { store, memory, input, compile, evaluate, first_evaluation: true })
    }

    pub(super) fn rows(&mut self, inputs: Value, projection: &str, raw_bars: bool, market_window: Option<(usize, i64)>) -> Result<Vec<Value>> {
        let (market_window, market_label) = market_window.map_or((0, None), |(size, time)| (size, Some(time)));
        let row_count = inputs.get("bars").or_else(|| inputs.pointer("/features/data/featureRows")).and_then(Value::as_array)
            .map_or(0, Vec::len).max(market_window);
        let vector_fuel = (row_count.saturating_sub(2) as u64)
            .saturating_mul(FUEL_PER_VECTOR_ROW).min(MAX_VECTOR_FUEL);
        // The first call may load standard-library modules from the frozen
        // guest. Subsequent single-bar calls retain the smaller fixed budget.
        let budget = if std::mem::take(&mut self.first_evaluation) { FIRST_EVALUATION_FUEL } else { EVALUATION_FUEL };
        let mut response = self.exchange(
            self.evaluate.clone(),
            &json!({"inputs":inputs,"projection":projection,"rawBars":raw_bars,
                "marketWindow":market_window,"marketLabel":market_label}),
            budget + vector_fuel, "evaluate",
        )?;
        serde_json::from_value(response["result"].take()).map_err(Into::into)
    }

    fn exchange(&mut self, command: TypedFunc<(), u64>, request: &Value, base_fuel: u64, phase: &str) -> Result<Value> {
        let request = serde_json::to_vec(request)?;
        if request.is_empty() || request.len() > MAX_MESSAGE_BYTES {
            return Err(invalid("coded_signal_input_too_large"));
        }
        let fuel = base_fuel + request.len() as u64 * 800;
        self.store.set_fuel(fuel)?;
        let offset = self.input.call(&mut self.store, request.len() as u32)? as usize;
        if offset == 0 {
            return Err(invalid("coded_signal_allocation_failed"));
        }
        self.memory.write(&mut self.store, offset, &request)?;
        let result = command.call(&mut self.store, ())
            .map_err(|error| invalid(format!("coded_signal_vm_failed ({phase}): {}", error.root_cause())))?;
        let bytes = result as u32 as usize;
        if bytes == 0 || bytes > MAX_MESSAGE_BYTES {
            return Err(invalid("coded_signal_output_size_invalid"));
        }
        let mut output = vec![0; bytes];
        self.memory.read(&self.store, (result >> 32) as usize, &mut output)?;
        let response: Value = serde_json::from_slice(&output)?;
        if let Some(error) = response["error"].as_str() {
            return Err(invalid(format!("coded_signal_failed: {error}")));
        }
        Ok(response)
    }
}
