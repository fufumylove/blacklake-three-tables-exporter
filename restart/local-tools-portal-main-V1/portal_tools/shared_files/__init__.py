"""Department-controlled shared files, independent of tool upload history."""


def initialize(store, departments):
    from .preview import PreviewService
    store.initialize(departments)
    PreviewService(store).ensure_worker()
