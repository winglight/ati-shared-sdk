"""Transactional, disk-backed feature evidence capture for existing extractors.

The extractor remains owned by the consuming runtime. Only explicit carried
context rows are removed; observations, schema and canonicalization stay intact.
"""
from copy import copy, deepcopy
from .event_rows import ReplayEventRows


class HistoricalFeatureTraceRows(ReplayEventRows):
    """Run-owned evidence; empty schemas resolve only on real consumption.

    Zero-row placeholders have no computed values. They may acquire the first
    actually consumed output's metadata, never metadata from a future bar.
    Nonempty metadata conflicts remain errors, exactly as canonical artifacts.
    """
    def __init__(self):
        super().__init__()
        self._empty_nodes = {}
        self._resolved_meta = {}
        self._declared_schemas = {}

    def publish(self, observations):
        pending, resolved = dict(self._empty_nodes), deepcopy(self._resolved_meta)
        declarations = deepcopy(self._declared_schemas)
        with self.atomic_write():
            for raw in observations:
                item = dict(raw)
                is_placeholder = item.pop('_emptySchemaPending', False)
                schema_declaration = item.pop('_declaredEmptyContextSchema', False)
                identity = (item.get('nodeId'), item.get('nodeType'))
                output = item.get('output') or {}
                meta = output.get('meta') or {}
                if schema_declaration and not is_placeholder and identity not in declarations:
                    declarations[identity] = {key: deepcopy(schema_declaration[key])
                        for key in ('featureNames', 'preservedInputFields') if key in meta and key in schema_declaration}
                if identity in declarations:
                    # Only derived name lists become a declared schema after
                    # empty-context warmup. Every actual/dynamic row field is
                    # retained; all other nonempty metadata remains strict.
                    meta = {**meta, **declarations[identity],
                            'fieldSchemaPolicy': 'declared_empty_context.v1'}
                    output = {**output, 'meta': meta}
                    item['output'] = output
                if is_placeholder:
                    if identity in resolved:
                        item['output'] = {**output, 'meta': resolved[identity]}
                    elif identity in pending:
                        continue  # identical zero-value observation coalesces canonically
                    else:
                        pending[identity] = len(self)
                else:
                    if identity in resolved and resolved[identity] != meta:
                        from ..schemas.unified_runtime import UnifiedRuntimeContractError
                        raise UnifiedRuntimeContractError('chunked runtime feature observation metadata is inconsistent')
                    resolved[identity] = deepcopy(meta)
                    if identity in pending:
                        index = pending.pop(identity)
                        placeholder = self[index]
                        self.replace(index, {**placeholder, 'output': {**placeholder['output'], 'meta': deepcopy(meta)}})
                super().append(item)
        self._empty_nodes, self._resolved_meta = pending, resolved
        self._declared_schemas = declarations

    def extend(self, rows):
        self.publish(rows)

    def extend_atomic(self, rows):
        self.publish(rows)

    def clear(self):
        super().clear()
        self._empty_nodes.clear()
        self._resolved_meta.clear()
        self._declared_schemas.clear()


class HistoricalFeatureTracePages:
    def __init__(self, destination, extractor):
        if not isinstance(destination, (list, ReplayEventRows)):
            raise TypeError('historical_trace_destination_requires_atomic_append')
        self.destination = destination
        self.extractor = extractor
        self.pending = None

    def begin(self):
        if self.pending is not None:
            raise RuntimeError('historical_trace_transaction_already_open')
        self.pending = ReplayEventRows()

    def append_result_page(self, result):
        if self.pending is None:
            raise RuntimeError('historical_trace_transaction_missing')
        projection = copy(result)
        projection.node_runs = []
        placeholders = set()
        declarations = {}
        for raw in result.node_runs:
            node = copy(raw)
            output = node.output
            if isinstance(output, dict) and output.get('type') == 'feature_set':
                data, meta = output.get('data') or {}, output.get('meta') or {}
                count = meta.get('incrementalReplayContextRows', 0)
                rows = data.get('featureRows')
                if rows and meta.get('emptyContextProvenance'):
                    declarations[(raw.node_id, raw.node_type)] = meta.get('declaredTraceSchema') or {}
                if not rows and 'emptyContextSchema' in meta:
                    placeholders.add((raw.node_id, raw.node_type))
                if type(count) is not int or count < 0 or (count and (rows is None or count > len(rows))):
                    raise ValueError('historical_trace_context_count_invalid')
                node.output = {**output, 'meta': {k: (0 if k in {
                    'incrementalReplayContextRows', 'incrementalReplayRetainedRows'} else v)
                    for k, v in meta.items() if k not in {'emptyContextSchema','emptyContextProvenance','declaredContextSchema','declaredTraceSchema'}}, 'data': {**data,
                    **({'featureRows': rows[count:]} if rows is not None else {})}}
            projection.node_runs.append(node)
        for observation in self.extractor(projection):
            if (observation.get('nodeId'), observation.get('nodeType')) in declarations:
                observation = {**observation, '_declaredEmptyContextSchema': declarations[(observation['nodeId'],observation['nodeType'])]}
            if (observation.get('nodeId'), observation.get('nodeType')) in placeholders:
                observation = {**observation, '_emptySchemaPending': True}
            output = observation.get('output') or {}
            data = output.get('data') or {}
            rows = data.get('featureRows')
            if isinstance(rows, list) and len(rows) > 128:
                for start in range(0, len(rows), 128):
                    self.pending.append({**observation, 'output': {**output,
                        'data': {**data, 'featureRows': rows[start:start + 128]}}})
            else:
                self.pending.append(observation)

    def commit(self):
        if self.pending is None:
            raise RuntimeError('historical_trace_transaction_missing')
        if isinstance(self.destination, HistoricalFeatureTraceRows):
            self.destination.publish(self.pending)
        elif isinstance(self.destination, ReplayEventRows):
            if any((row.get('_emptySchemaPending') or row.get('_declaredEmptyContextSchema')) for row in self.pending):
                raise TypeError('empty_trace_schema_requires_HistoricalFeatureTraceRows')
            self.destination.extend_atomic(self.pending)
        else:
            if any((row.get('_emptySchemaPending') or row.get('_declaredEmptyContextSchema')) for row in self.pending):
                raise TypeError('empty_trace_schema_requires_HistoricalFeatureTraceRows')
            previous = len(self.destination)
            try:
                self.destination.extend(self.pending)
            except BaseException:
                del self.destination[previous:]
                raise
        self.pending.close()
        self.pending = None

    def abort(self):
        if self.pending is not None:
            self.pending.close()
            self.pending = None
