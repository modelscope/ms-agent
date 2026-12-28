# Copyright (c) ModelScope Contributors. All rights reserved.
import httpx


def httpx_for_sdk(sdk):
    """Match transports and byte streams to this SDK, even if both HTTPX
    distributions are installed and the other provider uses a different one.
    """
    timeout = getattr(sdk, 'Timeout', None)
    if timeout is not None and timeout is not httpx.Timeout:
        import httpx2
        if timeout is httpx2.Timeout:
            return httpx2
    return httpx
