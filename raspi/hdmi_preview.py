"""Position the camera and local UI independently on the scanner display."""

import logging

import numpy as np
from picamera2.previews.drm_preview import DrmPreview, pykms


class PanelPreview(DrmPreview):
    """Keep Picamera2's camera plane and use its overlay plane for either width."""

    def __init__(self):
        super().__init__(width=640, height=480)
        self._buffers = []
        self.wide = False
        try:
            mode = self.crtc.mode
            width, height = mode.hdisplay, mode.vdisplay
            if width >= 640 and height >= 480:
                self.window = ((width - 640) // 2, (height - 480) // 2, 640, 480)
                self.wide = width >= 800
        except (AttributeError, RuntimeError, TypeError):
            logging.warning("Cannot read HDMI mode, using a 640 × 480 preview")
        logging.info("HDMI preview at %s, wide overlay %s", self.window, self.wide)

    def show_panel(self, pixels):
        """Present an 800 × 480 RGBA panel. Only the scanner loop calls this."""
        if self.overlay_plane is None:
            raise RuntimeError("Overlays not supported on this device")
        if len(self._buffers) < 2:
            fb = pykms.DumbFramebuffer(self.card, 800, 480, "AB24")
            view = np.ndarray((480, 800, 4), dtype=np.uint8, buffer=fb.map(0),
                              strides=(fb.stride(0), 4, 1))
            self._buffers.insert(0, (fb, view))
        fb, view = self._buffers[0]
        view[:] = pixels
        x, y, _, _ = self.window
        # Picamera2 only changes the overlay plane when set_overlay supplies
        # a new buffer. Its regular camera commits can leave this plane alone.
        with self.lock:
            request = pykms.AtomicReq(self.card)
            request.add_plane(self.overlay_plane, fb, self.crtc, (0, 0, 800, 480),
                              (x - 80, y, 800, 480))
            result = request.commit_sync()
            if result:
                raise RuntimeError(f"HDMI overlay commit failed ({result})")
            # Only reuse a buffer once the display has switched away from it.
            self._buffers.reverse()

    def set_overlay(self, overlay):
        """Return to the normal camera-sized overlay for all other screens."""
        super().set_overlay(overlay)
        self._buffers.clear()

    def stop(self):
        self._buffers.clear()
        super().stop()
