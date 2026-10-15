import ast
from pathlib import Path


def test_shared_runner_transport_does_not_import_native_provider_implementations():
    root=Path(__file__).resolve().parents[1]/'src/ati_shared_sdk/common/broker'
    violations=[]
    for path in root.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            names=[node.module or ''] if isinstance(node,ast.ImportFrom) else ([alias.name for alias in node.names] if isinstance(node,ast.Import) else [])
            for name in names:
                package=name.split('.')[0]
                if package in {'ib_async','ib_insync','alpaca','ccxt'} or package.startswith('algo_trader_broker_adapter_'):
                    violations.append(f'{path.name}:{node.lineno}: {name}')
    assert not violations,'Native SDK dependencies in shared transport: '+str(violations)
