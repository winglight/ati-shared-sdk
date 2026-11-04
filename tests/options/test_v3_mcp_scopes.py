"""New Local v3 tools retain the original explicit OAuth capability boundary."""
from ati_shared_sdk.common.options.local_mcp import TOOLS,mcp_write_required
from ati_shared_sdk.common.options.oauth_scopes import TOOL_SCOPES,required_scopes


def test_every_advertised_tool_has_explicit_delegation_scopes():
    assert {tool.name for tool in TOOLS}<=set(TOOL_SCOPES)
    for suffix in ('submit_direct_order','direct_control','direct_cancel','save_terminal_preferences'):
        name='local_options_'+suffix
        payload=dict(jsonrpc='2.0',id=1,method='tools/call',params=dict(name=name,arguments={}))
        assert required_scopes(payload)=={'local-options:connect','local-options:trade'}
        assert mcp_write_required(payload)
    for suffix in ('direct_history','chain','direct_controls'):
        payload=dict(jsonrpc='2.0',id=1,method='tools/call',params=dict(name='local_options_'+suffix,arguments={}))
        assert required_scopes(payload)=={'local-options:connect','local-options:read'}
        assert not mcp_write_required(payload)
    assert required_scopes(dict(jsonrpc='2.0',method='tools/call',params=dict(name='local_options_submit_direct_order')))==None
