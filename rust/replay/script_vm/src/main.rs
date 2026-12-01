//! CPU and memory bounds are enforced by the host WebAssembly runtime.

use std::cell::RefCell;

use rustpython_vm::{
    AsObject, Interpreter, PyRef, PyResult, VirtualMachine, builtins::{PyCode, PyDict, PyList},
    compiler::Mode, function::ArgMapping, py_serde, scope::Scope,
};
use serde_json::{Value, json};

const MAX_MESSAGE_BYTES: usize = 64 * 1024 * 1024;
const CONTRACT: &str = include_str!(
    "../../../../src/ati_shared_sdk/common/workflow_runtime/coded_signal_contract.py"
);

struct Program {
    interpreter: Interpreter,
    contract: PyRef<PyDict>,
    code: PyRef<PyCode>,
    entry: String,
    config: Value,
    market_history: PyRef<PyList>,
}

thread_local! {
    static INPUT: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
    static OUTPUT: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
    static PROGRAM: RefCell<Option<Program>> = const { RefCell::new(None) };
}

#[unsafe(no_mangle)]
extern "C" fn ati_input(len: u32) -> u32 {
    INPUT.with_borrow_mut(|bytes| {
        if len == 0 || len as usize > MAX_MESSAGE_BYTES {
            return 0;
        }
        bytes.resize(len as usize, 0);
        bytes.as_mut_ptr() as u32
    })
}

fn input() -> serde_json::Result<Value> {
    INPUT.with_borrow(|bytes| serde_json::from_slice(bytes))
}

fn response(value: Value) -> u64 {
    OUTPUT.with_borrow_mut(|bytes| {
        bytes.clear();
        if serde_json::to_writer(&mut *bytes, &value).is_err() || bytes.len() > MAX_MESSAGE_BYTES {
            bytes.clear();
            bytes.extend_from_slice(br#"{"error":"coded_signal_output_too_large"}"#);
        }
        ((bytes.as_ptr() as u64) << 32) | bytes.len() as u64
    })
}

fn python_error(vm: &VirtualMachine, error: rustpython_vm::builtins::PyBaseExceptionRef) -> String {
    let mut formatted = String::new();
    if vm.write_exception(&mut formatted, &error).is_ok() && !formatted.is_empty() {
        return formatted;
    }
    error.class().name().to_string()
}

impl Program {
    fn compile(config: Value) -> Result<Self, String> {
        let source = config["sourceCode"].as_str().filter(|source| !source.is_empty())
            .or_else(|| config["code"].as_str()).map(str::trim).filter(|source| !source.is_empty())
            .ok_or_else(|| "coded_signal_source_required".to_owned())?;
        let entry = config["entryFunction"].as_str().map(str::trim).filter(|entry| !entry.is_empty())
            .unwrap_or("generate_signal").to_owned();
        let builder = Interpreter::builder(Default::default());
        let native: Vec<_> = rustpython_stdlib::stdlib_module_defs(&builder.ctx).into_iter()
            // The native ZoneInfo constructor resolves a lazy import through
            // the caller's restricted builtins. Use the frozen stdlib fallback.
            .filter(|module| module.name.as_str() != "_zoneinfo").collect();
        let interpreter = builder.add_native_modules(&native)
            .add_frozen_modules(rustpython_pylib::FROZEN_STDLIB).build();
        let (contract, code, market_history) = interpreter.enter(|vm| {
            let scope = vm.new_scope_with_builtins();
            let contract = vm.compile(CONTRACT, Mode::Exec, "<ati-studio-contract>".to_owned())
                .map_err(|error| error.to_string())?;
            vm.run_code_obj(contract, scope.clone())
                .map_err(|error| python_error(vm, error))?;
            let code = vm.compile(source, Mode::Exec, "<coded-signal>".to_owned()).map_err(|error| error.to_string())?;
            Ok::<_, String>((scope.globals, code, vm.ctx.new_list(Vec::new())))
        })?;
        Ok(Self { interpreter, contract, code, entry, config, market_history })
    }

    fn evaluate(&self, inputs: Value) -> Result<Value, String> {
        self.interpreter.enter(|vm| self.call(vm, inputs).map_err(|error| python_error(vm, error)))
    }

    fn call(&self, vm: &VirtualMachine, mut evaluation: Value) -> PyResult<Value> {
        let globals = self.contract.get_item("coded_signal_globals", vm)?
            .call((), vm)?.downcast::<PyDict>().map_err(|_| vm.new_type_error("script globals must be a dict"))?;
        let locals = vm.ctx.new_dict();
        vm.run_code_obj(self.code.clone(), Scope::new(Some(ArgMapping::from_dict_exact(locals.clone())), globals.clone()))?;
        for (key, value) in locals.into_iter() {
            globals.set_item(key.as_object(), value, vm)?;
        }
        let payload = |value: Value| py_serde::deserialize(vm, value)
            .map_err(|error| vm.new_value_error(error.to_string()));
        let inputs = payload(evaluation["inputs"].take())?;
        let inputs = self.contract.get_item("coded_signal_restore_inputs", vm)?
            .call((inputs, evaluation["rawBars"].as_bool().unwrap_or_default(),
                evaluation["marketWindow"].as_u64().unwrap_or_default(), self.market_history.clone()), vm)?;
        let latest = self.contract.get_item("coded_signal_feature_latest", vm)?
            .call((inputs.get_item("features", vm).unwrap_or_else(|_| vm.ctx.none()),), vm)?;
        let helpers = self.contract.get_item("coded_signal_helpers", vm)?.call((latest.clone(),), vm)?;
        let entry = globals.get_item(self.entry.as_str(), vm)?;
        let result = entry.call((inputs, payload(self.config.clone())?, helpers), vm)?;
        let wrapped = self.contract.get_item("wrap_coded_signal_result", vm)?.call((result, latest), vm)?;
        let market_label = payload(evaluation["marketLabel"].take())?;
        let projection = evaluation["projection"].as_str().unwrap_or("$");
        let rows = self.contract.get_item("coded_signal_rows", vm)?
            .call((wrapped, vm.ctx.new_str(projection), market_label), vm)?;
        py_serde::serialize(vm, rows.as_object(), serde_json::value::Serializer)
            .map_err(|error| vm.new_value_error(error.to_string()))
    }
}

#[unsafe(no_mangle)]
extern "C" fn ati_compile() -> u64 {
    PROGRAM.replace(None);
    match input().map_err(|error| error.to_string()).and_then(Program::compile) {
        Ok(program) => {
            PROGRAM.replace(Some(program));
            response(json!({"ready": true}))
        }
        Err(error) => response(json!({"error": error})),
    }
}

#[unsafe(no_mangle)]
extern "C" fn ati_evaluate() -> u64 {
    let result = input().map_err(|error| error.to_string()).and_then(|inputs| {
        PROGRAM.with_borrow(|slot| {
            slot.as_ref().ok_or_else(|| "coded_signal_not_compiled".to_owned())?.evaluate(inputs)
        })
    });
    response(match result {
        Ok(result) => json!({"result": result}),
        Err(error) => json!({"error": error}),
    })
}

fn main() {}
