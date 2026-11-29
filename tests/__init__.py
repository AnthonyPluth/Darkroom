import functools
import ssl

try:
    from darkroom import tls
except ImportError:  # the worker image's browser tests run without the app package
    pass
else:
    real_client_context = tls.client_context
    system_context = functools.cache(real_client_context)

    def client_context(cafile: str | None = None) -> ssl.SSLContext:
        return system_context() if cafile is None else real_client_context(cafile)

    tls.client_context = client_context
