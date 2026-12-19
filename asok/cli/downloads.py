"""Verified downloads of the pinned third-party tools.

SECURITY: these files are executed on the developer's machine or served to
browsers. HTTPS proves which server answered, not that the file is the one we
reviewed, so each version is pinned together with its SHA-256.

When a version changes, its new checksums must be added here: an unknown file is
refused. Compare them with the publisher's own (Tailwind's ``sha256sums.txt``,
npm's ``dist.integrity``).
"""

from __future__ import annotations

import hashlib
import os
import urllib.request

_TIMEOUT = 60  # seconds without any data

CHECKSUMS = {
    "tailwindcss@4.3.5/macos-arm64": "f3f4f5d1727e2b693b8f1c9a1492b5dd87008c86ea286bee1589cb458e6235fc",
    "tailwindcss@4.3.5/macos-x64": "a63702686a3ed048b3135d84a73be49ea9d47f880c9b20e54b3ef60934ad8cdf",
    "tailwindcss@4.3.5/linux-x64": "e47695cee3f0d90623a91f3939b08bdee610eb5ad99340adff9d4145b284d6cc",
    "tailwindcss@4.3.5/linux-arm64": "ffcd0d21dbd7c605dc12743ff0c0b47debc963c86b399674084c1c8f2c96ecad",
    "tailwindcss@4.3.5/windows-x64.exe": "2803583268c53f4713e89943e211081fddb186c0a4a7d07b5c342c6ae853ec95",
    "libwebp@1.6.0/mac-arm64": "bc6bf84cc70f3f8574fba797d1e4a7dea4feebe9fa4be919f202413ea2b3b8f2",
    "libwebp@1.6.0/mac-x86-64": "f112dd83b420ab2a4b27d46610d9827ddf4200216023281de378647ecca31c2a",
    "libwebp@1.6.0/linux-x86-64": "1c5ffab71efecefa0e3c23516c3a3a1dccb45cc310ae1095c6f14ae268e38067",
    "libwebp@1.6.0/linux-aarch64": "69f5eebe203e0f3942fe37986209a1725741be19c152950a4283b376c95ec798",
    "libwebp@1.6.0/windows-x64": "48886f506b21f62e4661f0f4cbfca19800897c385128e8902542d29a950c93f1",
    "esbuild@0.28.2/darwin-arm64": "1980cde09749094452b20d36ff267585ccb3f72749c7bc97291cd9996ccf5a2a",
    "esbuild@0.28.2/darwin-x64": "abb6a7a895aaf2cc0df36fecc3bf0042479ffec51a643a056d54e9109f27db55",
    "esbuild@0.28.2/linux-x64": "9573bb2233aab0f9ea7647d5cca9726113cc1768de61d66b17267f4db84488f6",
    "esbuild@0.28.2/linux-arm64": "a96dbfa41d3ef5dbd1ef22b1c10d5187be9267e86093a870f06402a7ec931596",
    "esbuild@0.28.2/win32-x64": "7286c3611b6f1f4c4d9ec90adcbc478407ff0d28ead96567f361d53e67613e19",
    "graphiql/react.min.js": "d949f1c3687aedadcedac85261865f29b17cd273997e7f6b2bfc53b2f9d4c4dd",
    "graphiql/react-dom.min.js": "35f4f974f4b2bcd44da73963347f8952e341f83909e4498227d4e26b98f66f0d",
    "graphiql/graphiql.min.js": "78dc47f8087b67dba9f5a2584d0c9c83236ecbde77cd867013d46a7f9ac7fabe",
    "graphiql/graphiql.min.css": "c13cdf9f5ddafa92cc079acc7b2b0f3d1d613bbc744b049e408f9c9f0ed575b1",
}


def matches_checksum(name: str, content: bytes) -> bool:
    return hashlib.sha256(content).hexdigest() == CHECKSUMS.get(name)


def fetch_verified(url: str, name: str) -> bytes:
    """Download ``url`` and return its content only if it is the pinned file."""
    if not url.startswith("https://"):
        raise RuntimeError("Security error: only HTTPS downloads are allowed")
    if name not in CHECKSUMS:
        raise RuntimeError(f"Security error: no checksum is pinned for {name}")
    try:
        with urllib.request.urlopen(url, timeout=_TIMEOUT) as response:
            content = response.read()
    except Exception as e:
        raise RuntimeError(f"Download failed from {url}: {e}") from e
    if not matches_checksum(name, content):
        raise RuntimeError(
            f"Security error: {name} does not match its pinned checksum. "
            f"Nothing was installed. Source: {url}"
        )
    return content


def install_file(path: str, content: bytes, executable: bool = False) -> None:
    """Write ``path`` in one step: an interruption never leaves half a file."""
    partial = f"{path}.part"
    with open(partial, "wb") as f:
        f.write(content)
    if executable:
        os.chmod(partial, 0o755)
    os.replace(partial, path)
