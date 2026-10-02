"""Utilities for configuring API documentation user interfaces."""

from __future__ import annotations

import html
import json
import textwrap

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

__all__ = [
    "configure_docs_ui",
    "configure_redoc_docs",
    "DEFAULT_REDOC_JS_URL",
    "DEFAULT_SWAGGER_JS_URL",
    "DEFAULT_SWAGGER_CSS_URL",
    "DEFAULT_SWAGGER_FAVICON_URL",
]

DEFAULT_REDOC_JS_URL = "https://cdn.redoc.ly/redoc/latest/bundles/redoc.standalone.js"
DEFAULT_SWAGGER_JS_URL = (
    "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui-bundle.js"
)
DEFAULT_SWAGGER_CSS_URL = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.9.0/swagger-ui.css"
DEFAULT_SWAGGER_FAVICON_URL = "https://fastapi.tiangolo.com/img/favicon.png"


def _normalise_title(raw: str | None, fallback: str) -> str:
    text = (raw or "").strip()
    return text or fallback


def _build_redoc_html(
    *,
    openapi_url: str,
    page_title: str,
    redoc_js_url: str,
    include_auth_panel: bool,
) -> str:
    escaped_title = html.escape(page_title, quote=False)
    json_openapi_url = json.dumps(openapi_url)
    json_page_title = json.dumps(page_title)
    json_include_auth = json.dumps(include_auth_panel)
    html_template = textwrap.dedent(
        f"""
        <!DOCTYPE html>
        <html lang=\"en\">
          <head>
            <meta charset=\"utf-8\" />
            <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
            <title>{escaped_title}</title>
            <link rel=\"preconnect\" href=\"https://cdn.redoc.ly\" />
            <style>
              :root {{
                color-scheme: light dark;
              }}

              html {{
                height: 100%;
                overflow: hidden;
              }}

              body {{
                margin: 0;
                font-family: "Segoe UI", system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
                background: #0f172a;
                color: #e2e8f0;
                height: 100%;
                min-height: 100%;
                overflow: hidden;
                display: flex;
                flex-direction: column;
              }}

              .docs-wrapper {{
                flex: 1 1 auto;
                display: flex;
                flex-direction: column;
              }}

              .docs-toolbar {{
                background: linear-gradient(135deg, #0ea5e9, #6366f1);
                color: #fff;
                padding: 1.5rem clamp(1rem, 4vw, 3rem);
                box-shadow: 0 4px 20px rgba(15, 23, 42, 0.35);
                position: sticky;
                top: 0;
                z-index: 10;
              }}

              .docs-toolbar__inner {{
                display: flex;
                flex-direction: column;
                gap: 1.25rem;
              }}

              .docs-toolbar__title {{
                margin: 0;
                font-size: clamp(1.5rem, 2.5vw, 2.25rem);
                font-weight: 600;
                letter-spacing: -0.01em;
              }}

              .docs-toolbar__subtitle {{
                margin: 0.35rem 0 0;
                font-size: 0.95rem;
                max-width: 48rem;
                line-height: 1.5;
                opacity: 0.92;
              }}

              .docs-toolbar__meta {{
                display: flex;
                flex-wrap: wrap;
                gap: 0.5rem;
                align-items: center;
                font-size: 0.9rem;
                color: rgba(255, 255, 255, 0.92);
                padding: 0.85rem 1rem;
                background: rgba(15, 23, 42, 0.18);
                border-radius: 0.85rem;
                box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.18);
              }}

              .docs-toolbar__meta-label {{
                font-weight: 600;
                letter-spacing: 0.04em;
                text-transform: uppercase;
              }}

              .docs-toolbar__meta-link {{
                color: #fdf4ff;
                text-decoration: underline;
                word-break: break-all;
              }}

              .docs-toolbar__button {{
                border: none;
                border-radius: 999px;
                padding: 0.45rem 1.1rem;
                font-size: 0.85rem;
                font-weight: 600;
                cursor: pointer;
                transition: transform 0.12s ease, box-shadow 0.12s ease;
                background: rgba(15, 23, 42, 0.2);
                color: #fff;
                box-shadow: 0 6px 16px rgba(15, 23, 42, 0.22);
              }}

              .docs-toolbar__button:hover {{
                transform: translateY(-1px);
                box-shadow: 0 12px 24px rgba(15, 23, 42, 0.28);
              }}

              .docs-auth {{
                display: grid;
                grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
                gap: 1rem;
                align-items: end;
              }}

              .docs-auth__field label {{
                display: flex;
                flex-direction: column;
                gap: 0.4rem;
                font-size: 0.85rem;
                text-transform: uppercase;
                letter-spacing: 0.08em;
              }}

              .docs-auth__field input {{
                border: none;
                border-radius: 0.65rem;
                padding: 0.6rem 0.75rem;
                font-size: 0.95rem;
                color: #0f172a;
                background: #f8fafc;
                box-shadow: inset 0 0 0 1px rgba(15, 23, 42, 0.08);
              }}

              .docs-auth__actions {{
                display: flex;
                gap: 0.75rem;
                flex-wrap: wrap;
              }}

              .docs-auth__button {{
                border: none;
                border-radius: 999px;
                padding: 0.55rem 1.35rem;
                font-size: 0.9rem;
                font-weight: 600;
                cursor: pointer;
                transition: transform 0.12s ease, box-shadow 0.12s ease;
                background: rgba(15, 23, 42, 0.15);
                color: #fff;
              }}

              .docs-auth__button--primary {{
                background: rgba(255, 255, 255, 0.2);
                box-shadow: 0 10px 25px rgba(15, 23, 42, 0.2);
              }}

              .docs-auth__button:hover {{
                transform: translateY(-1px);
                box-shadow: 0 12px 25px rgba(15, 23, 42, 0.25);
              }}

              .docs-auth__status {{
                font-size: 0.85rem;
                opacity: 0.85;
              }}

              .docs-content {{
                flex: 1 1 auto;
                position: relative;
                background: #f1f5f9;
                overflow: auto;
              }}

              .docs-content__container {{
                width: 100%;
                min-height: 100%;
              }}

              .docs-error {{
                display: none;
                margin: 2rem auto;
                max-width: 42rem;
                padding: 1.25rem 1.5rem;
                border-radius: 0.75rem;
                background: rgba(239, 68, 68, 0.12);
                color: #991b1b;
                font-size: 0.95rem;
                line-height: 1.5;
                box-shadow: 0 16px 32px rgba(15, 23, 42, 0.18);
              }}

              .docs-error[data-visible=\"true\"] {{
                display: block;
              }}

              @media (max-width: 720px) {{
                .docs-toolbar__inner {{
                  gap: 1rem;
                }}

                .docs-toolbar__meta {{
                  flex-direction: column;
                  align-items: flex-start;
                }}

                .docs-auth__actions {{
                  justify-content: stretch;
                }}

                .docs-auth__button {{
                  width: 100%;
                  text-align: center;
                }}
              }}
            </style>
          </head>
          <body>
            <div class=\"docs-wrapper\">
              <header class=\"docs-toolbar\">
                <div class=\"docs-toolbar__inner\">
                  <div>
                    <h1 class=\"docs-toolbar__title\">{escaped_title}</h1>
                    <p class=\"docs-toolbar__subtitle\">Interactive API documentation powered by Redocly with built-in authentication helpers and grouped navigation.</p>
                  </div>
                  <div class=\"docs-toolbar__meta\" data-testid=\"docs-openapi-panel\">
                    <span class=\"docs-toolbar__meta-label\">OpenAPI JSON</span>
                    <a
                      class=\"docs-toolbar__meta-link\"
                      href={json_openapi_url}
                      target=\"_blank\"
                      rel=\"noopener noreferrer\"
                      data-testid=\"docs-openapi-url\"
                    >{html.escape(openapi_url)}</a>
                    <button type=\"button\" class=\"docs-toolbar__button\" data-testid=\"docs-openapi-copy\">Copy link</button>
                  </div>
                  <section class=\"docs-auth\" data-testid=\"docs-auth-panel\">
                    <div class=\"docs-auth__field\">
                      <label>
                        Header name
                        <input type=\"text\" placeholder=\"Authorization\" data-testid=\"docs-auth-header-input\" autocomplete=\"off\" spellcheck=\"false\" />
                      </label>
                    </div>
                    <div class=\"docs-auth__field\">
                      <label>
                        Header value
                        <input type=\"text\" placeholder=\"Bearer &lt;token&gt;\" data-testid=\"docs-auth-token-input\" autocomplete=\"off\" spellcheck=\"false\" />
                      </label>
                    </div>
                    <div class=\"docs-auth__actions\">
                      <button type=\"button\" class=\"docs-auth__button docs-auth__button--primary\" data-testid=\"docs-auth-apply\">Apply</button>
                      <button type=\"button\" class=\"docs-auth__button\" data-testid=\"docs-auth-clear\">Clear</button>
                    </div>
                    <p class=\"docs-auth__status\" data-testid=\"docs-auth-status\"></p>
                  </section>
                </div>
              </header>
              <main class=\"docs-content\">
                <div class=\"docs-error\" data-testid=\"docs-error\"></div>
                <div id=\"docs-redoc-container\" class=\"docs-content__container\" data-testid=\"docs-redoc-container\"></div>
              </main>
            </div>
            <script src=\"{redoc_js_url}\"></script>
            <script>
              (function () {{
                const OPENAPI_URL = {json_openapi_url};
                const PAGE_TITLE = {json_page_title};
                const INCLUDE_AUTH = {json_include_auth};
                const RESOLVED_OPENAPI_URL = (() => {{
                  try {{
                    return new URL(OPENAPI_URL, window.location.href).href;
                  }} catch (error) {{
                    console.warn('Unable to resolve OpenAPI URL', error);
                    return OPENAPI_URL;
                  }}
                }})();
                const STORAGE_TOKEN_KEY = "algo-trader.docs.token";
                const STORAGE_HEADER_KEY = "algo-trader.docs.header";
                const FETCH_FLAG_KEY = "algoTraderDocsFetchWrapped";

                function $(selector) {{
                  return document.querySelector(selector);
                }}

                function persist(key, value) {{
                  try {{
                    if (value) {{
                      sessionStorage.setItem(key, value);
                    }} else {{
                      sessionStorage.removeItem(key);
                    }}
                  }} catch (err) {{
                    console.warn("Unable to persist state", err);
                  }}
                }}

                function retrieve(key, fallback) {{
                  try {{
                    const value = sessionStorage.getItem(key);
                    return value === null ? fallback : value;
                  }} catch (err) {{
                    console.warn("Unable to read state", err);
                    return fallback;
                  }}
                }}

                function setAuthState(headerName, headerValue) {{
                  window.__algoTraderDocsHeader = headerName || "";
                  window.__algoTraderDocsToken = headerValue || "";
                }}

                function wrapFetch() {{
                  if (window[FETCH_FLAG_KEY]) {{
                    return;
                  }}
                  const originalFetch = window.fetch ? window.fetch.bind(window) : null;
                  if (!originalFetch) {{
                    return;
                  }}

                  window.fetch = function (input, init) {{
                    const headerName = window.__algoTraderDocsHeader;
                    const headerValue = window.__algoTraderDocsToken;
                    if (!headerName || !headerValue) {{
                      return originalFetch(input, init);
                    }}

                    const makeHeaders = (base) => {{
                      const headers = new Headers(base || undefined);
                      if (!headers.has(headerName)) {{
                        headers.set(headerName, headerValue);
                      }}
                      return headers;
                    }};

                    if (input instanceof Request) {{
                      const headers = makeHeaders(init && init.headers ? init.headers : input.headers);
                      const request = new Request(input, Object.assign({{}}, init || {{}}, {{ headers }}));
                      return originalFetch(request);
                    }}

                    const finalInit = Object.assign({{}}, init || {{}});
                    finalInit.headers = makeHeaders(finalInit.headers);
                    return originalFetch(input, finalInit);
                  }};

                  window[FETCH_FLAG_KEY] = true;
                }}

                function formatStatus(headerName, headerValue) {{
                  if (!headerName || !headerValue) {{
                    return "Authentication header disabled";
                  }}
                  return "Sending " + headerName + " on requests";
                }}

                function setupOpenApiPanel() {{
                  const panel = $('[data-testid="docs-openapi-panel"]');
                  if (!panel) {{
                    return;
                  }}

                  const link = panel.querySelector('[data-testid="docs-openapi-url"]');
                  if (link) {{
                    link.setAttribute('href', RESOLVED_OPENAPI_URL);
                    link.textContent = RESOLVED_OPENAPI_URL;
                  }}

                  const copyButton = panel.querySelector('[data-testid="docs-openapi-copy"]');
                  if (!copyButton) {{
                    return;
                  }}

                  const canUseClipboard = Boolean(navigator?.clipboard?.writeText);
                  if (!canUseClipboard) {{
                    copyButton.setAttribute('hidden', 'hidden');
                    return;
                  }}

                  copyButton.addEventListener('click', async () => {{
                    try {{
                      await navigator.clipboard.writeText(RESOLVED_OPENAPI_URL);
                      copyButton.textContent = 'Copied!';
                      setTimeout(() => {{
                        copyButton.textContent = 'Copy link';
                      }}, 2000);
                    }} catch (error) {{
                      console.warn('Unable to copy OpenAPI URL', error);
                    }}
                  }});
                }}

                function setupAuthPanel() {{
                  const panel = $('[data-testid="docs-auth-panel"]');
                  if (!panel) {{
                    return;
                  }}

                  if (!INCLUDE_AUTH) {{
                    panel.setAttribute('hidden', 'hidden');
                    return;
                  }}

                  const headerInput = $('[data-testid="docs-auth-header-input"]');
                  const tokenInput = $('[data-testid="docs-auth-token-input"]');
                  const applyButton = $('[data-testid="docs-auth-apply"]');
                  const clearButton = $('[data-testid="docs-auth-clear"]');
                  const statusLabel = $('[data-testid="docs-auth-status"]');

                  const storedHeader = retrieve(STORAGE_HEADER_KEY, "Authorization");
                  const storedToken = retrieve(STORAGE_TOKEN_KEY, "");

                  if (headerInput) {{
                    headerInput.value = storedHeader;
                  }}
                  if (tokenInput) {{
                    tokenInput.value = storedToken;
                  }}

                  setAuthState(storedHeader, storedToken);
                  if (statusLabel) {{
                    statusLabel.textContent = formatStatus(storedHeader, storedToken);
                  }}

                  function applyAuth() {{
                    const headerName = headerInput ? headerInput.value.trim() : "";
                    const tokenValue = tokenInput ? tokenInput.value.trim() : "";
                    setAuthState(headerName, tokenValue);
                    persist(STORAGE_HEADER_KEY, headerName);
                    persist(STORAGE_TOKEN_KEY, tokenValue);
                    if (statusLabel) {{
                      statusLabel.textContent = formatStatus(headerName, tokenValue);
                    }}
                  }}

                  applyButton?.addEventListener('click', applyAuth);
                  clearButton?.addEventListener('click', () => {{
                    if (headerInput) {{
                      headerInput.value = 'Authorization';
                    }}
                    if (tokenInput) {{
                      tokenInput.value = '';
                    }}
                    setAuthState('Authorization', '');
                    persist(STORAGE_HEADER_KEY, 'Authorization');
                    persist(STORAGE_TOKEN_KEY, '');
                    if (statusLabel) {{
                      statusLabel.textContent = formatStatus('Authorization', '');
                    }}
                  }});
                }}

                function normaliseGroupLabel(label) {{
                  const cleaned = label.replace(/[-_]+/g, ' ');
                  return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
                }}

                function deriveTagGroups(spec) {{
                  if (!spec || !Array.isArray(spec.tags)) {{
                    return [];
                  }}

                  const groups = new Map();
                  const general = [];

                  for (const tag of spec.tags) {{
                    if (!tag || typeof tag.name !== 'string') {{
                      continue;
                    }}
                    const name = tag.name.trim();
                    if (!name) {{
                      continue;
                    }}

                    const split = name.split(/[./]/);
                    if (split.length > 1) {{
                      const groupKey = split[0].trim();
                      if (!groupKey) {{
                        general.push(name);
                        continue;
                      }}
                      if (!groups.has(groupKey)) {{
                        groups.set(groupKey, {{
                          name: normaliseGroupLabel(groupKey),
                          tags: [],
                        }});
                      }}
                      groups.get(groupKey).tags.push(name);
                      continue;
                    }}

                    general.push(name);
                  }}

                  const result = Array.from(groups.values()).sort((a, b) => a.name.localeCompare(b.name));
                  if (general.length) {{
                    result.push({{
                      name: 'General',
                      tags: Array.from(new Set(general)),
                    }});
                  }}
                  return result;
                }}

                function showError(message) {{
                  const errorBox = $('[data-testid="docs-error"]');
                  if (!errorBox) {{
                    return;
                  }}
                  errorBox.textContent = message;
                  errorBox.setAttribute('data-visible', 'true');
                }}

                async function loadSpec() {{
                  const response = await fetch(RESOLVED_OPENAPI_URL, {{ cache: 'no-store' }});
                  if (!response.ok) {{
                    throw new Error('Failed to load OpenAPI document (status ' + response.status + ')');
                  }}
                  return response.json();
                }}

                function getScrollOffset() {{
                  const toolbar = document.querySelector('.docs-toolbar');
                  return toolbar ? toolbar.offsetHeight : 0;
                }}

                async function renderRedoc() {{
                  try {{
                    const spec = await loadSpec();
                    const tagGroups = deriveTagGroups(spec);
                    const options = {{
                      scrollYOffset: getScrollOffset(),
                      hideDownloadButton: false,
                      expandResponses: '200,201',
                      pathInMiddlePanel: true,
                      untrustedSpec: false,
                      suppressWarnings: true,
                      hideHostname: false,
                      showExtensions: true,
                      features: {{
                        search: {{
                          enabled: true,
                        }},
                        tryIt: {{
                          enabled: true,
                          credentialsPolicy: 'include',
                        }},
                      }},
                    }};

                    if (tagGroups.length) {{
                      options.tagGroups = tagGroups;
                    }}

                    const container = document.getElementById('docs-redoc-container');
                    if (!container) {{
                      throw new Error('Missing Redoc container element');
                    }}

                    document.title = PAGE_TITLE;
                    Redoc.init(spec, options, container);
                  }} catch (error) {{
                    console.error('Unable to render documentation', error);
                    showError(error.message || 'Unable to render documentation UI.');
                  }}
                }}

                function init() {{
                  wrapFetch();
                  setupOpenApiPanel();
                  setupAuthPanel();
                  renderRedoc();
                }}

                if (document.readyState === 'loading') {{
                  document.addEventListener('DOMContentLoaded', init);
                }} else {{
                  init();
                }}
              }})();
            </script>
          </body>
        </html>
        """
    )

    return html_template


def _build_swagger_html(
    *,
    openapi_url: str,
    page_title: str,
    swagger_js_url: str,
    swagger_css_url: str,
    swagger_favicon_url: str,
    include_auth_panel: bool,
) -> str:
    escaped_title = html.escape(page_title, quote=False)
    json_openapi_url = json.dumps(openapi_url)
    json_page_title = json.dumps(page_title)
    json_include_auth = json.dumps(include_auth_panel)
    html_template = textwrap.dedent(
        f"""
        <!DOCTYPE html>
        <html lang=\"en\">
          <head>
            <meta charset=\"utf-8\" />
            <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
            <title>{escaped_title}</title>
            <link rel=\"preconnect\" href=\"https://cdn.jsdelivr.net\" />
            <link rel=\"stylesheet\" href=\"{swagger_css_url}\" />
            <link rel=\"shortcut icon\" href=\"{swagger_favicon_url}\" />
            <style>
              :root {{
                color-scheme: light dark;
              }}

              body {{
                margin: 0;
                font-family: "Segoe UI", system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
                background: #0f172a;
                color: #e2e8f0;
                min-height: 100vh;
                display: flex;
                flex-direction: column;
              }}

              .docs-wrapper {{
                flex: 1 1 auto;
                display: flex;
                flex-direction: column;
              }}

              .docs-toolbar {{
                background: linear-gradient(135deg, #0ea5e9, #6366f1);
                color: #fff;
                padding: 1.5rem clamp(1rem, 4vw, 3rem);
                box-shadow: 0 4px 20px rgba(15, 23, 42, 0.35);
                position: sticky;
                top: 0;
                z-index: 10;
              }}

              .docs-toolbar__inner {{
                display: flex;
                flex-direction: column;
                gap: 1.25rem;
              }}

              .docs-toolbar__title {{
                margin: 0;
                font-size: clamp(1.5rem, 2.5vw, 2.25rem);
                font-weight: 600;
                letter-spacing: -0.01em;
              }}

              .docs-toolbar__subtitle {{
                margin: 0.35rem 0 0;
                font-size: 0.95rem;
                max-width: 48rem;
                line-height: 1.5;
                opacity: 0.92;
              }}

              .docs-toolbar__meta {{
                display: flex;
                flex-wrap: wrap;
                gap: 0.5rem;
                align-items: center;
                font-size: 0.9rem;
                color: rgba(255, 255, 255, 0.92);
                padding: 0.85rem 1rem;
                background: rgba(15, 23, 42, 0.18);
                border-radius: 0.85rem;
                box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.18);
              }}

              .docs-toolbar__meta-label {{
                font-weight: 600;
                letter-spacing: 0.04em;
                text-transform: uppercase;
              }}

              .docs-toolbar__meta-link {{
                color: #fdf4ff;
                text-decoration: underline;
                word-break: break-all;
              }}

              .docs-toolbar__button {{
                border: none;
                border-radius: 999px;
                padding: 0.45rem 1.1rem;
                font-size: 0.85rem;
                font-weight: 600;
                cursor: pointer;
                transition: transform 0.12s ease, box-shadow 0.12s ease;
                background: rgba(15, 23, 42, 0.2);
                color: #fff;
                box-shadow: 0 6px 16px rgba(15, 23, 42, 0.22);
              }}

              .docs-toolbar__button:hover {{
                transform: translateY(-1px);
                box-shadow: 0 12px 24px rgba(15, 23, 42, 0.28);
              }}

              .docs-auth {{
                display: grid;
                grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
                gap: 1rem;
                align-items: end;
              }}

              .docs-auth__field label {{
                display: flex;
                flex-direction: column;
                gap: 0.4rem;
                font-size: 0.85rem;
                text-transform: uppercase;
                letter-spacing: 0.08em;
              }}

              .docs-auth__field input {{
                border: none;
                border-radius: 0.65rem;
                padding: 0.6rem 0.75rem;
                font-size: 0.95rem;
                color: #0f172a;
                background: #f8fafc;
                box-shadow: inset 0 0 0 1px rgba(15, 23, 42, 0.08);
              }}

              .docs-auth__actions {{
                display: flex;
                gap: 0.75rem;
                flex-wrap: wrap;
              }}

              .docs-auth__button {{
                border: none;
                border-radius: 999px;
                padding: 0.55rem 1.35rem;
                font-size: 0.9rem;
                font-weight: 600;
                cursor: pointer;
                transition: transform 0.12s ease, box-shadow 0.12s ease;
                background: rgba(15, 23, 42, 0.15);
                color: #fff;
              }}

              .docs-auth__button--primary {{
                background: rgba(255, 255, 255, 0.2);
                box-shadow: 0 10px 25px rgba(15, 23, 42, 0.2);
              }}

              .docs-auth__button:hover {{
                transform: translateY(-1px);
                box-shadow: 0 12px 25px rgba(15, 23, 42, 0.25);
              }}

              .docs-auth__status {{
                font-size: 0.85rem;
                opacity: 0.85;
              }}

              .docs-content {{
                flex: 1 1 auto;
                position: relative;
                background: #f1f5f9;
              }}

              .docs-content__container {{
                width: 100%;
                height: 100%;
              }}

              .docs-error {{
                display: none;
                margin: 2rem auto;
                max-width: 42rem;
                padding: 1.25rem 1.5rem;
                border-radius: 0.75rem;
                background: rgba(239, 68, 68, 0.12);
                color: #991b1b;
                font-size: 0.95rem;
                line-height: 1.5;
                box-shadow: 0 16px 32px rgba(15, 23, 42, 0.18);
              }}

              .docs-error[data-visible=\"true\"] {{
                display: block;
              }}

              @media (max-width: 720px) {{
                .docs-toolbar__inner {{
                  gap: 1rem;
                }}

                .docs-toolbar__meta {{
                  flex-direction: column;
                  align-items: flex-start;
                }}

                .docs-auth__actions {{
                  justify-content: stretch;
                }}

                .docs-auth__button {{
                  width: 100%;
                  text-align: center;
                }}
              }}
            </style>
          </head>
          <body>
            <div class=\"docs-wrapper\">
              <header class=\"docs-toolbar\">
                <div class=\"docs-toolbar__inner\">
                  <div>
                    <h1 class=\"docs-toolbar__title\">{escaped_title}</h1>
                    <p class=\"docs-toolbar__subtitle\">Interactive API documentation powered by Swagger UI with built-in authentication helpers.</p>
                  </div>
                  <div class=\"docs-toolbar__meta\" data-testid=\"docs-openapi-panel\">
                    <span class=\"docs-toolbar__meta-label\">OpenAPI JSON</span>
                    <a
                      class=\"docs-toolbar__meta-link\"
                      href={json_openapi_url}
                      target=\"_blank\"
                      rel=\"noopener noreferrer\"
                      data-testid=\"docs-openapi-url\"
                    >{html.escape(openapi_url)}</a>
                    <button type=\"button\" class=\"docs-toolbar__button\" data-testid=\"docs-openapi-copy\">Copy link</button>
                  </div>
                  <section class=\"docs-auth\" data-testid=\"docs-auth-panel\">
                    <div class=\"docs-auth__field\">
                      <label>
                        Header name
                        <input type=\"text\" placeholder=\"Authorization\" data-testid=\"docs-auth-header-input\" autocomplete=\"off\" spellcheck=\"false\" />
                      </label>
                    </div>
                    <div class=\"docs-auth__field\">
                      <label>
                        Header value
                        <input type=\"text\" placeholder=\"Bearer &lt;token&gt;\" data-testid=\"docs-auth-token-input\" autocomplete=\"off\" spellcheck=\"false\" />
                      </label>
                    </div>
                    <div class=\"docs-auth__actions\">
                      <button type=\"button\" class=\"docs-auth__button docs-auth__button--primary\" data-testid=\"docs-auth-apply\">Apply</button>
                      <button type=\"button\" class=\"docs-auth__button\" data-testid=\"docs-auth-clear\">Clear</button>
                    </div>
                    <p class=\"docs-auth__status\" data-testid=\"docs-auth-status\"></p>
                  </section>
                </div>
              </header>
              <main class=\"docs-content\">
                <div class=\"docs-error\" data-testid=\"docs-error\"></div>
                <div id=\"docs-swagger-ui\" class=\"docs-content__container\" data-testid=\"docs-swagger-container\"></div>
              </main>
            </div>
            <script src=\"{swagger_js_url}\"></script>
            <script>
              (function () {{
                const OPENAPI_URL = {json_openapi_url};
                const PAGE_TITLE = {json_page_title};
                const INCLUDE_AUTH = {json_include_auth};
                const RESOLVED_OPENAPI_URL = (() => {{
                  try {{
                    return new URL(OPENAPI_URL, window.location.href).href;
                  }} catch (error) {{
                    console.warn('Unable to resolve OpenAPI URL', error);
                    return OPENAPI_URL;
                  }}
                }})();
                const STORAGE_TOKEN_KEY = "algo-trader.docs.token";
                const STORAGE_HEADER_KEY = "algo-trader.docs.header";

                function $(selector) {{
                  return document.querySelector(selector);
                }}

                function persist(key, value) {{
                  try {{
                    if (value) {{
                      sessionStorage.setItem(key, value);
                    }} else {{
                      sessionStorage.removeItem(key);
                    }}
                  }} catch (err) {{
                    console.warn("Unable to persist state", err);
                  }}
                }}

                function retrieve(key, fallback) {{
                  try {{
                    const value = sessionStorage.getItem(key);
                    return value === null ? fallback : value;
                  }} catch (err) {{
                    console.warn("Unable to read state", err);
                    return fallback;
                  }}
                }}

                function setAuthState(headerName, headerValue) {{
                  window.__algoTraderDocsHeader = headerName || "";
                  window.__algoTraderDocsToken = headerValue || "";
                }}

                function formatStatus(headerName, headerValue) {{
                  if (!headerName || !headerValue) {{
                    return "Authentication header disabled";
                  }}
                  return "Sending " + headerName + " on requests";
                }}

                function setupOpenApiPanel() {{
                  const panel = $('[data-testid="docs-openapi-panel"]');
                  if (!panel) {{
                    return;
                  }}

                  const link = panel.querySelector('[data-testid="docs-openapi-url"]');
                  if (link) {{
                    link.setAttribute('href', RESOLVED_OPENAPI_URL);
                    link.textContent = RESOLVED_OPENAPI_URL;
                  }}

                  const copyButton = panel.querySelector('[data-testid="docs-openapi-copy"]');
                  if (!copyButton) {{
                    return;
                  }}

                  const canUseClipboard = Boolean(navigator?.clipboard?.writeText);
                  if (!canUseClipboard) {{
                    copyButton.setAttribute('hidden', 'hidden');
                    return;
                  }}

                  copyButton.addEventListener('click', async () => {{
                    try {{
                      await navigator.clipboard.writeText(RESOLVED_OPENAPI_URL);
                      copyButton.textContent = 'Copied!';
                      setTimeout(() => {{
                        copyButton.textContent = 'Copy link';
                      }}, 2000);
                    }} catch (error) {{
                      console.warn('Unable to copy OpenAPI URL', error);
                    }}
                  }});
                }}

                function setupAuthPanel() {{
                  const panel = $('[data-testid="docs-auth-panel"]');
                  if (!panel) {{
                    return;
                  }}

                  if (!INCLUDE_AUTH) {{
                    panel.setAttribute('hidden', 'hidden');
                    return;
                  }}

                  const headerInput = $('[data-testid="docs-auth-header-input"]');
                  const tokenInput = $('[data-testid="docs-auth-token-input"]');
                  const applyButton = $('[data-testid="docs-auth-apply"]');
                  const clearButton = $('[data-testid="docs-auth-clear"]');
                  const statusLabel = $('[data-testid="docs-auth-status"]');

                  const storedHeader = retrieve(STORAGE_HEADER_KEY, "Authorization");
                  const storedToken = retrieve(STORAGE_TOKEN_KEY, "");

                  if (headerInput) {{
                    headerInput.value = storedHeader;
                  }}
                  if (tokenInput) {{
                    tokenInput.value = storedToken;
                  }}

                  setAuthState(storedHeader, storedToken);
                  if (statusLabel) {{
                    statusLabel.textContent = formatStatus(storedHeader, storedToken);
                  }}

                  function applyAuth() {{
                    const headerName = headerInput ? headerInput.value.trim() : "";
                    const tokenValue = tokenInput ? tokenInput.value.trim() : "";
                    setAuthState(headerName, tokenValue);
                    persist(STORAGE_HEADER_KEY, headerName);
                    persist(STORAGE_TOKEN_KEY, tokenValue);
                    if (statusLabel) {{
                      statusLabel.textContent = formatStatus(headerName, tokenValue);
                    }}
                  }}

                  applyButton?.addEventListener('click', applyAuth);
                  clearButton?.addEventListener('click', () => {{
                    if (headerInput) {{
                      headerInput.value = 'Authorization';
                    }}
                    if (tokenInput) {{
                      tokenInput.value = '';
                    }}
                    setAuthState('Authorization', '');
                    persist(STORAGE_HEADER_KEY, 'Authorization');
                    persist(STORAGE_TOKEN_KEY, '');
                    if (statusLabel) {{
                      statusLabel.textContent = formatStatus('Authorization', '');
                    }}
                  }});
                }}

                function showError(message) {{
                  const errorBox = $('[data-testid="docs-error"]');
                  if (!errorBox) {{
                    return;
                  }}
                  errorBox.textContent = message;
                  errorBox.setAttribute('data-visible', 'true');
                }}

                function renderSwagger() {{
                  const container = document.getElementById('docs-swagger-ui');
                  if (!container) {{
                    showError('Missing Swagger container element');
                    return;
                  }}

                  document.title = PAGE_TITLE;
                  SwaggerUIBundle({{
                    url: RESOLVED_OPENAPI_URL,
                    dom_id: '#docs-swagger-ui',
                    presets: [
                      SwaggerUIBundle.presets.apis,
                      SwaggerUIBundle.SwaggerUIStandalonePreset,
                    ],
                    layout: 'BaseLayout',
                    requestInterceptor: (request) => {{
                      const headerName = window.__algoTraderDocsHeader;
                      const headerValue = window.__algoTraderDocsToken;
                      if (headerName && headerValue) {{
                        request.headers = request.headers || {{}};
                        if (!request.headers[headerName]) {{
                          request.headers[headerName] = headerValue;
                        }}
                      }}
                      return request;
                    }},
                  }});
                }}

                function init() {{
                  setupOpenApiPanel();
                  setupAuthPanel();
                  try {{
                    renderSwagger();
                  }} catch (error) {{
                    console.error('Unable to render documentation', error);
                    showError(error.message || 'Unable to render documentation UI.');
                  }}
                }}

                if (document.readyState === 'loading') {{
                  document.addEventListener('DOMContentLoaded', init);
                }} else {{
                  init();
                }}
              }})();
            </script>
          </body>
        </html>
        """
    )

    return html_template


def _register_redoc_route(
    app: FastAPI,
    *,
    docs_url: str | None,
    openapi_url: str,
    title: str | None,
    redoc_js_url: str,
    include_auth_panel: bool,
) -> None:
    if not docs_url:
        return

    page_title = _normalise_title(title, "API documentation")
    html_content = _build_redoc_html(
        openapi_url=openapi_url,
        page_title=page_title,
        redoc_js_url=redoc_js_url,
        include_auth_panel=include_auth_panel,
    )

    async def redoc_handler() -> HTMLResponse:
        return HTMLResponse(content=html_content)

    app.add_api_route(
        docs_url,
        redoc_handler,
        methods=["GET"],
        include_in_schema=False,
        name="redoc_docs",
    )


def _register_swagger_route(
    app: FastAPI,
    *,
    docs_url: str | None,
    openapi_url: str,
    title: str | None,
    swagger_js_url: str,
    swagger_css_url: str,
    swagger_favicon_url: str,
    include_auth_panel: bool,
) -> None:
    if not docs_url:
        return

    page_title = _normalise_title(title, "API documentation")
    html_content = _build_swagger_html(
        openapi_url=openapi_url,
        page_title=page_title,
        swagger_js_url=swagger_js_url,
        swagger_css_url=swagger_css_url,
        swagger_favicon_url=swagger_favicon_url,
        include_auth_panel=include_auth_panel,
    )

    async def swagger_handler() -> HTMLResponse:
        return HTMLResponse(content=html_content)

    app.add_api_route(
        docs_url,
        swagger_handler,
        methods=["GET"],
        include_in_schema=False,
        name="swagger_docs",
    )


def configure_docs_ui(
    app: FastAPI,
    *,
    docs_url: str | None,
    openapi_url: str,
    title: str | None = None,
    swagger_js_url: str = DEFAULT_SWAGGER_JS_URL,
    swagger_css_url: str = DEFAULT_SWAGGER_CSS_URL,
    swagger_favicon_url: str = DEFAULT_SWAGGER_FAVICON_URL,
) -> None:
    """Mount a Swagger UI documentation page with auth helpers."""

    _register_swagger_route(
        app,
        docs_url=docs_url,
        openapi_url=openapi_url,
        title=title,
        swagger_js_url=swagger_js_url,
        swagger_css_url=swagger_css_url,
        swagger_favicon_url=swagger_favicon_url,
        include_auth_panel=True,
    )


def configure_redoc_docs(
    app: FastAPI,
    *,
    docs_url: str | None,
    openapi_url: str,
    title: str | None = None,
    redoc_js_url: str = DEFAULT_REDOC_JS_URL,
) -> None:
    """Expose a Redocly renderer for services that expect a documentation page."""

    _register_redoc_route(
        app,
        docs_url=docs_url,
        openapi_url=openapi_url,
        title=title,
        redoc_js_url=redoc_js_url,
        include_auth_panel=True,
    )
