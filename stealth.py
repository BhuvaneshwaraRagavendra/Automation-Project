"""
stealth.py — Anti-fingerprint JS injection for Chrome.

Injects JavaScript that randomizes browser fingerprint signals before
any page is loaded, making the browser appear as a regular user rather
than an automated Selenium session.

Call stealth_driver(driver) once after creating each driver instance.
"""
import random
import logging

logger = logging.getLogger(__name__)

# Common realistic screen resolutions
_RESOLUTIONS = [
    (1920, 1080), (1920, 1080), (1920, 1080),   # most common × 3 weight
    (1366, 768),  (1366, 768),                    # second most common × 2
    (1440, 900),  (1536, 864),  (1280, 800),
    (1600, 900),  (2560, 1440),
]

_LANGUAGES = [
    ["en-US", "en"],
    ["en-US", "en", "fr"],
    ["en-GB", "en"],
    ["en-US", "en", "es"],
]

_PLATFORMS = [
    "Win32", "Win32", "Win32",   # weight toward Windows (most common)
    "MacIntel", "MacIntel",
    "Linux x86_64",
]

_WEBGL_VENDORS = [
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 620 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 580 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Intel Inc.", "Intel Iris OpenGL Engine"),
    ("Apple Inc.", "Apple GPU"),
]


def stealth_driver(driver):
    """
    Apply anti-fingerprinting patches to a ChromeDriver instance.
    Must be called before navigating to any page.
    Uses Chrome DevTools Protocol (CDP) to inject scripts that run
    in every new document context (before any page JS executes).
    """
    try:
        res_w, res_h = random.choice(_RESOLUTIONS)
        languages = random.choice(_LANGUAGES)
        platform = random.choice(_PLATFORMS)
        webgl_vendor, webgl_renderer = random.choice(_WEBGL_VENDORS)
        # Slight canvas noise seed (1-255) — randomizes per-pixel canvas output
        canvas_noise = random.randint(1, 255)
        hw_concurrency = random.choice([4, 6, 8, 8, 12, 16])   # CPU cores
        device_memory = random.choice([4, 8, 8, 16])             # GB
        color_depth = 24

        script = f"""
// ── 1. Remove webdriver flag ─────────────────────────────────────────────
Object.defineProperty(navigator, 'webdriver', {{
    get: () => undefined,
    configurable: true
}});

// ── 2. Realistic screen dimensions ───────────────────────────────────────
Object.defineProperties(window.screen, {{
    width:       {{ get: () => {res_w}, configurable: true }},
    height:      {{ get: () => {res_h}, configurable: true }},
    availWidth:  {{ get: () => {res_w}, configurable: true }},
    availHeight: {{ get: () => {res_h - 40}, configurable: true }},
    colorDepth:  {{ get: () => {color_depth}, configurable: true }},
    pixelDepth:  {{ get: () => {color_depth}, configurable: true }},
}});
Object.defineProperty(window, 'innerWidth',  {{ get: () => {res_w}, configurable: true }});
Object.defineProperty(window, 'innerHeight', {{ get: () => {res_h - 80}, configurable: true }});
Object.defineProperty(window, 'outerWidth',  {{ get: () => {res_w}, configurable: true }});
Object.defineProperty(window, 'outerHeight', {{ get: () => {res_h}, configurable: true }});

// ── 3. Realistic navigator properties ────────────────────────────────────
Object.defineProperty(navigator, 'platform',       {{ get: () => '{platform}', configurable: true }});
Object.defineProperty(navigator, 'languages',      {{ get: () => {languages}, configurable: true }});
Object.defineProperty(navigator, 'language',       {{ get: () => '{languages[0]}', configurable: true }});
Object.defineProperty(navigator, 'hardwareConcurrency', {{ get: () => {hw_concurrency}, configurable: true }});
Object.defineProperty(navigator, 'deviceMemory',   {{ get: () => {device_memory}, configurable: true }});

// ── 4. Remove automation-specific chrome.runtime artefacts ───────────────
if (window.chrome && window.chrome.runtime) {{
    delete window.chrome.runtime.onConnect;
    delete window.chrome.runtime.onMessage;
}}
if (!window.chrome) window.chrome = {{}};
if (!window.chrome.app) window.chrome.app = {{ isInstalled: false, InstallState: {{}}, RunningState: {{}} }};

// ── 5. WebGL vendor / renderer spoofing ──────────────────────────────────
(function() {{
    const getParam = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(param) {{
        if (param === 37445) return '{webgl_vendor}';
        if (param === 37446) return '{webgl_renderer}';
        return getParam.call(this, param);
    }};
    if (window.WebGL2RenderingContext) {{
        const getParam2 = WebGL2RenderingContext.prototype.getParameter;
        WebGL2RenderingContext.prototype.getParameter = function(param) {{
            if (param === 37445) return '{webgl_vendor}';
            if (param === 37446) return '{webgl_renderer}';
            return getParam2.call(this, param);
        }};
    }}
}})();

// ── 6. Canvas noise — unique per session, consistent within session ───────
(function() {{
    const noise = {canvas_noise};
    const origToDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function(type) {{
        const ctx = this.getContext('2d');
        if (ctx) {{
            const imgData = ctx.getImageData(0, 0, this.width, this.height);
            for (let i = 0; i < imgData.data.length; i += 4) {{
                imgData.data[i]     = Math.min(255, imgData.data[i]     + (noise % 3) - 1);
                imgData.data[i + 1] = Math.min(255, imgData.data[i + 1] + ((noise >> 2) % 3) - 1);
            }}
            ctx.putImageData(imgData, 0, 0);
        }}
        return origToDataURL.apply(this, arguments);
    }};
    const origGetContext = HTMLCanvasElement.prototype.getContext;
}})();

// ── 7. Permissions API ────────────────────────────────────────────────────
if (navigator.permissions) {{
    const origQuery = navigator.permissions.query;
    navigator.permissions.query = function(params) {{
        if (params.name === 'notifications') {{
            return Promise.resolve({{ state: 'denied', onchange: null }});
        }}
        return origQuery.apply(this, arguments);
    }};
}}

// ── 8. Plugin array (automated Chrome has 0 plugins) ─────────────────────
Object.defineProperty(navigator, 'plugins', {{
    get: () => {{
        const plugins = [
            {{ name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer' }},
            {{ name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai' }},
            {{ name: 'Native Client', filename: 'internal-nacl-plugin' }},
        ];
        plugins.item = (i) => plugins[i];
        plugins.namedItem = (name) => plugins.find(p => p.name === name) || null;
        plugins.refresh = () => {{}};
        Object.defineProperty(plugins, 'length', {{ get: () => plugins.length }});
        return plugins;
    }},
    configurable: true
}});

// ── 9. MimeTypes ─────────────────────────────────────────────────────────
Object.defineProperty(navigator, 'mimeTypes', {{
    get: () => {{
        const types = [
            {{ type: 'application/pdf', suffixes: 'pdf', description: '' }},
            {{ type: 'application/x-google-chrome-pdf', suffixes: 'pdf', description: 'Portable Document Format' }},
        ];
        types.item = (i) => types[i];
        types.namedItem = (name) => types.find(t => t.type === name) || null;
        Object.defineProperty(types, 'length', {{ get: () => types.length }});
        return types;
    }},
    configurable: true
}});

// ── 10. Block external-protocol link navigation (mailto:, tel:, etc.) ────
// Without this, clicking a mailto: or tel: link opens an OS dialog
// ("Open with...") that freezes the browser until dismissed by a human.
(function() {{
    var _BLOCKED = ['mailto:', 'tel:', 'skype:', 'whatsapp:', 'ms-outlook:',
                    'callto:', 'sms:', 'facetime:', 'zoommtg:'];
    document.addEventListener('click', function(e) {{
        var el = e.target;
        // Walk up the DOM — the click target may be a child of the <a>
        for (var i = 0; i < 5; i++) {{
            if (!el) break;
            if (el.tagName === 'A' && el.href) {{
                var href = el.href.toLowerCase();
                for (var j = 0; j < _BLOCKED.length; j++) {{
                    if (href.indexOf(_BLOCKED[j]) === 0) {{
                        e.preventDefault();
                        e.stopPropagation();
                        return;
                    }}
                }}
                break;
            }}
            el = el.parentElement;
        }}
    }}, true);  // capture phase — fires before the page's own handlers
}})();
"""

        # CDP: inject into every new document (before any page JS runs)
        driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
            "source": script
        })
        logger.debug("Stealth patches applied via CDP")

    except Exception as e:
        logger.warning(f"Stealth injection failed (non-fatal): {e}")
