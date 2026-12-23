"""Self-check for the idle screen and album transitions. Run from the project folder: python -m tests.test_display"""
import _thread
import os
import time

from PIL import Image

import spotify_matrix as sm

RED, BLUE = (255, 0, 0), (0, 0, 255)


class FakeDisplay:
    def __init__(self, *_):
        FakeDisplay.frames = []

    def show(self, image):
        self.frames.append(image.copy())

    def clear(self):
        pass


def play(*flags):
    """Run the real display loop: nothing playing, then a red cover, then a blue one."""

    def fake_poll(spotify, state, lock, stop, seconds):
        for color in (None, RED, BLUE):
            with lock:
                state.image = Image.new("RGB", (640, 640), color) if color else None
                state.is_playing = bool(color)
            time.sleep(0.6)
        _thread.interrupt_main()

    sm.poll_spotify = fake_poll
    sm.MockDisplay = FakeDisplay
    sm.SpotifyClient.authorize = lambda self: None
    sm.run(sm.build_parser().parse_args(["--mock-output", "unused.png", "--token-cache", "no/such/file", *flags]))
    return FakeDisplay.frames


def main():
    old, new = Image.new("RGB", (64, 64), RED), Image.new("RGB", (64, 64), BLUE)
    for name in sm.TRANSITIONS[1:]:
        assert sm.render_transition(old, new, name, 0).tobytes() == old.tobytes(), name
        assert sm.render_transition(old, new, name, 1).tobytes() == new.tobytes(), name
        half = sm.render_transition(old, new, name, 0.5)
        blue = sum(half.getchannel("B").tobytes()) / (64 * 64 * 255)
        assert 0.4 < blue < 0.6, (name, blue)

    for size in (32, 64):
        logo = sm.render_idle(size)
        assert logo.size == (size, size)
        assert logo.getpixel((0, 0)) == (0, 0, 0)
        assert logo.getpixel((size // 2, size // 5)) == (30, 215, 96)

    os.environ.update(SPOTIFY_CLIENT_ID="x", SPOTIFY_CLIENT_SECRET="x")
    idle = sm.render_idle(64).tobytes()

    # Without a transition there is one draw per picture, so a still image is never resent.
    frames = play("--full-art", "--transition", "none")
    assert [f.tobytes() for f in frames] == [idle, old.tobytes(), new.tobytes()], len(frames)

    # With one, the animation runs between pictures, ends exactly on the new one, then stops.
    frames = play("--full-art", "--transition", "fade", "--transition-seconds", "0.3")
    assert frames[0].tobytes() == idle and frames[-1].tobytes() == new.tobytes()
    assert old.tobytes() in [f.tobytes() for f in frames]
    assert 7 <= len(frames) <= 17, len(frames)
    print("display checks passed")


if __name__ == "__main__":
    main()
