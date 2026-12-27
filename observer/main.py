import logging
import signal
import threading
import time
from types import FrameType

from sqlalchemy import select

from api.app.interfaces.queue import queue_collection
from api.app.interfaces.sources.connector import ChannelUpdate, WakeOnChange
from api.app.interfaces.sources.registry import CONNECTORS, observation_source
from api.app.models.db.generated import Position, Source
from api.app.models.db.session import provider_sessions
from api.app.models.errors import HubError
from api.app.services.observation import observed_positions, record_update

log = logging.getLogger(__name__)


def observe_folder(identifier: str, location: str) -> None:
    try:
        with provider_sessions() as db:
            channel = db.scalar(
                select(Source).where(Source.id == identifier, Source.active)
            )
        if channel is None:
            return
        connector = observation_source(channel)
        if isinstance(connector, WakeOnChange) and connector.wait_for_change(location):
            queue_collection(identifier, location)
    except (OSError, HubError) as exc:
        log.warning("Observation failed for %s (%s)", identifier, type(exc).__name__)


def run() -> None:
    def receive(change: ChannelUpdate) -> None:
        with provider_sessions.begin() as db:
            record_update(db, change)

    runtimes = [
        runtime
        for cls in CONNECTORS.values()
        if (runtime := cls.background_runtime(receive)) is not None
    ]
    providers = [cls.id for cls in CONNECTORS.values() if issubclass(cls, WakeOnChange)]
    folders: dict[tuple[str, str], threading.Thread] = {}
    next_scan = 0.0
    stopping = threading.Event()

    def stop(signum: int, frame: FrameType | None) -> None:
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while not stopping.is_set():
            for runtime in runtimes:
                runtime.tick()
            if time.monotonic() >= next_scan:
                with provider_sessions() as db:
                    watched = db.execute(
                        observed_positions()
                        .where(Source.provider.in_(providers))
                        .with_only_columns(Position.channel_id, Position.location)
                    ).all()
                folders = {
                    key: thread for key, thread in folders.items() if thread.is_alive()
                }
                for channel, location in watched:
                    key = str(channel), location
                    if key not in folders:
                        thread = threading.Thread(
                            target=observe_folder, args=key, daemon=True
                        )
                        folders[key] = thread
                        thread.start()
                next_scan = time.monotonic() + 10
            stopping.wait(0.15)
    finally:
        for runtime in runtimes:
            runtime.close()


if __name__ == "__main__":
    run()
