"""Give isolated capture coordinators the same host-generation contract as start()."""
from functools import partial

from qtrade_agent.ossbox.capture import WechatCaptureCoordinator
from qtrade_agent.ossbox.institution import InstitutionCollectorHost


def open_capture_coordinator(host, *, grant_path):
    host._lease = object()
    host.active = True
    host._running = partial(InstitutionCollectorHost._running, host)
    host.capture = WechatCaptureCoordinator(host, grant_path=grant_path)
    return host.capture
