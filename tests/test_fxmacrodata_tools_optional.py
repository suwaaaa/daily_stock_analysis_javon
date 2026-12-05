# -*- coding: utf-8 -*-
"""FXMacroData tools must stay importable when the optional client wheel is absent.

requirements.txt skips ``fxmacrodata-public-client`` on Python 3.12 (Vercel's uv lock
cannot resolve it) and the published wheel URL has answered with an HTML error page,
so frozen desktop builds may not contain the package at all. The agent tool registry
must still build with an empty FXMacroData catalogue.
"""

import importlib
import sys


def test_tools_empty_when_client_package_missing(tmp_path) -> None:
    fake = tmp_path / "fxmacrodata_public"
    fake.mkdir()
    (fake / "__init__.py").write_text(
        'raise ImportError("simulated missing wheel")\n', encoding="utf-8"
    )

    mod = importlib.import_module("src.agent.tools.fxmacrodata_tools")
    sys.path.insert(0, str(tmp_path))
    saved = sys.modules.pop("fxmacrodata_public", None)
    try:
        reloaded = importlib.reload(mod)
        assert reloaded.FXMACRODATA_AVAILABLE is False
        assert reloaded.ALL_FXMACRODATA_TOOLS == []
        assert reloaded._available_operations() == []
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("fxmacrodata_public", None)
        if saved is not None:
            sys.modules["fxmacrodata_public"] = saved
        importlib.reload(mod)
