"""Existing executable graph, day/week grouping driven only by actual input bars."""
from tradeiq_graph_fixture import executable_source_graph,computation

def observed_period_graph():
 graph=executable_source_graph()
 for node in graph.nodes:
  if node.node_id in ('day','week'):
   day=node.node_id=='day'
   node.config={'version':'computation_transform.v1','computations':[computation('period_extrema',
       {'period':node.node_id,'timezone':'UTC','dayBoundary':'00:00','weekStartsOn':0,
        'highKind':'PDH' if day else 'PWH','lowKind':'PDL' if day else 'PWL',
        'eventsField':'sessionEvents' if day else 'dayEvents'},
       {'events':'dayEvents' if day else 'weekEvents','periodGrouping':'dayGrouping' if day else 'weekGrouping'},'2.0.0')]}
 return graph
