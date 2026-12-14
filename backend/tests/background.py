"""CSA-30 test helpers: request flows now return before `summarize_node` runs (it runs in a background task on the
TestClient's event loop; CSA-28's streamed chat turns run there too). Tests that read or update the checkpoint/ store right after a request, from their own
`asyncio.run` loop, must wait for that task first: otherwise they race it, and AsyncSqliteSaver's internal lock,
bound to the app's loop, raises "bound to a different event loop"."""
from fastapi.testclient import TestClient


def drain_graph_tasks(client: TestClient, timeout: float = 30) -> None:
    """Wait, on the app's own event loop, for every pending background task (summary, streamed turn) of `client`'s app."""
    graph_tasks = getattr(client.app.state, "graph_tasks", None)
    if graph_tasks is not None and client.portal is not None:
        client.portal.call(graph_tasks.drain, timeout)


class TaskDrainingTestClient(TestClient):
    """A TestClient that waits for pending background tasks after every request, like a customer who takes
    longer than the ~2 s summary to act next. Tests of the background behaviour itself use a plain TestClient."""

    def request(self, *args, **kwargs):
        response = super().request(*args, **kwargs)
        drain_graph_tasks(self)
        return response
