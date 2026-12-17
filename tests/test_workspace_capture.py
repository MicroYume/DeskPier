"""Single-frame capture uses only synthetic canvas streams, never the desktop."""

import base64
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from gateway.config import ROOT
from gateway.workspace.image import BINARY_LIMIT, validate_png


SCRIPT = ROOT / "gateway" / "static" / "capture.js"
ERROR = "无法完成本次截屏，请重试。"


class CaptureSourceTests(unittest.TestCase):
    def test_script_has_no_network_sharing_or_source_logging(self):
        source = SCRIPT.read_text("utf-8")
        for forbidden in (
            "fetch(", "XMLHttpRequest", "sendBeacon", "console.", "getUserMedia",
            "request_image", "localStorage", "indexedDB",
        ):
            self.assertNotIn(forbidden, source)

    @unittest.skipUnless(shutil.which("node"), "Optional Node syntax check")
    def test_javascript_syntax(self):
        subprocess.run(["node", "--check", str(SCRIPT)], check=True, capture_output=True)


@unittest.skipUnless(os.getenv("GATEWAY_EDGE_TEST") == "1", "Optional Edge + Playwright test")
class CaptureEdgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright

        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch(channel="msedge", headless=True)
        self.page = await self.browser.new_page()
        await self.page.goto("about:blank")
        await self.page.add_script_tag(path=str(SCRIPT))

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def test_video_fallback_success_is_synchronous_and_validator_compatible(self):
        result = await self.page.evaluate(
            """async () => {
              const source = document.createElement('canvas');
              source.width = 2000;
              source.height = 1000;
              const context = source.getContext('2d');
              context.fillStyle = '#336699';
              context.fillRect(0, 0, source.width, source.height);
              const stream = source.captureStream(1);
              Object.defineProperty(window, 'ImageCapture', { configurable: true, value: undefined });
              let stops = 0;
              for (const track of stream.getTracks()) {
                const stop = track.stop.bind(track);
                track.stop = () => { stops += 1; stop(); };
              }
              let synchronous = false;
              let synchronousCall = false;
              let calls = 0;
              let constraints = null;
              Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
                getDisplayMedia(value) {
                  calls += 1;
                  synchronousCall = synchronous;
                  constraints = value;
                  return Promise.resolve(stream);
                },
              }});
              synchronous = true;
              const pending = window.captureWorkspaceFrame();
              synchronous = false;
              const url = await pending;
              return {
                url, calls, synchronousCall, constraints, stops,
                states: stream.getTracks().map((track) => track.readyState),
              };
            }"""
        )
        self.assertEqual(result["calls"], 1)
        self.assertTrue(result["synchronousCall"])
        self.assertEqual(result["constraints"], {"video": True, "audio": False})
        self.assertEqual(result["stops"], 1)
        self.assertEqual(result["states"], ["ended"])
        clean = validate_png(result["url"])
        self.assertEqual((clean["width"], clean["height"]), (1600, 800))
        self.assertLessEqual(len(base64.b64decode(clean["data"])), BINARY_LIMIT)

    async def test_image_capture_success_closes_bitmap_and_stops_tracks(self):
        result = await self.page.evaluate(
            """async () => {
              const source = document.createElement('canvas');
              source.width = 20;
              source.height = 10;
              const stream = source.captureStream(1);
              const track = stream.getVideoTracks()[0];
              let stops = 0;
              const stop = track.stop.bind(track);
              track.stop = () => { stops += 1; stop(); };
              const bitmap = document.createElement('canvas');
              bitmap.width = 20;
              bitmap.height = 10;
              let closes = 0;
              bitmap.close = () => { closes += 1; };
              let grabs = 0;
              let sameTrack = false;
              window.ImageCapture = class {
                constructor(selected) { sameTrack = selected === track; }
                grabFrame() { grabs += 1; return Promise.resolve(bitmap); }
              };
              Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
                getDisplayMedia: () => Promise.resolve(stream),
              }});
              const url = await window.captureWorkspaceFrame();
              return { url, grabs, closes, stops, sameTrack, state: track.readyState };
            }"""
        )
        self.assertEqual(result["grabs"], 1)
        self.assertEqual(result["closes"], 1)
        self.assertEqual(result["stops"], 1)
        self.assertTrue(result["sameTrack"])
        self.assertEqual(result["state"], "ended")
        clean = validate_png(result["url"])
        self.assertEqual((clean["width"], clean["height"]), (20, 10))

    async def test_noisy_frame_shrinks_until_png_is_within_two_mib(self):
        result = await self.page.evaluate(
            """async () => {
              const source = document.createElement('canvas');
              source.width = 1600;
              source.height = 1200;
              const context = source.getContext('2d');
              const pixels = context.createImageData(source.width, source.height);
              let value = 0x12345678;
              for (let index = 0; index < pixels.data.length; index += 4) {
                value ^= value << 13;
                value ^= value >>> 17;
                value ^= value << 5;
                pixels.data[index] = value & 255;
                pixels.data[index + 1] = (value >>> 8) & 255;
                pixels.data[index + 2] = (value >>> 16) & 255;
                pixels.data[index + 3] = 255;
              }
              context.putImageData(pixels, 0, 0);
              const stream = source.captureStream(1);
              Object.defineProperty(window, 'ImageCapture', { configurable: true, value: undefined });
              Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
                getDisplayMedia: () => Promise.resolve(stream),
              }});
              let encodes = 0;
              const original = HTMLCanvasElement.prototype.toDataURL;
              HTMLCanvasElement.prototype.toDataURL = function (...args) {
                encodes += 1;
                return original.apply(this, args);
              };
              const url = await window.captureWorkspaceFrame();
              return { url, encodes, ended: stream.getTracks().every((track) => track.readyState === 'ended') };
            }"""
        )
        self.assertGreaterEqual(result["encodes"], 2)
        self.assertTrue(result["ended"])
        clean = validate_png(result["url"])
        self.assertLess(clean["width"] * clean["height"], 1600 * 1200)
        self.assertLessEqual(len(base64.b64decode(clean["data"])), BINARY_LIMIT)

    async def test_picker_and_frame_errors_are_fixed_and_stop_tracks(self):
        results = await self.page.evaluate(
            """async () => {
              const output = [];
              Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
                getDisplayMedia: () => Promise.reject(new DOMException('PRIVATE_SOURCE', 'NotAllowedError')),
              }});
              try { await window.captureWorkspaceFrame(); } catch (error) { output.push(error.message); }

              const source = document.createElement('canvas');
              source.width = source.height = 10;
              const stream = source.captureStream(1);
              Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
                getDisplayMedia: () => Promise.resolve(stream),
              }});
              window.ImageCapture = class {
                grabFrame() { return Promise.reject(new Error('PRIVATE_FRAME')); }
              };
              try { await window.captureWorkspaceFrame(); } catch (error) { output.push(error.message); }
              output.push(stream.getTracks().every((track) => track.readyState === 'ended'));
              return output;
            }"""
        )
        self.assertEqual(results, [ERROR, ERROR, True])
        self.assertNotIn("PRIVATE", " ".join(map(str, results)))

    async def test_abort_and_timeout_stop_late_streams(self):
        results = await self.page.evaluate(
            """async () => {
              const output = [];
              for (const mode of ['abort', 'timeout']) {
                const source = document.createElement('canvas');
                source.width = source.height = 10;
                const stream = source.captureStream(1);
                let stops = 0;
                for (const track of stream.getTracks()) {
                  const stop = track.stop.bind(track);
                  track.stop = () => { stops += 1; stop(); };
                }
                let select;
                Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
                  getDisplayMedia: () => new Promise((resolve) => { select = resolve; }),
                }});
                const controller = new AbortController();
                const nativeTimeout = window.setTimeout;
                if (mode === 'timeout') {
                  window.setTimeout = (callback, milliseconds, ...args) =>
                    nativeTimeout(callback, Math.min(milliseconds, 20), ...args);
                }
                const pending = window.captureWorkspaceFrame(controller.signal).catch((error) => error.message);
                if (mode === 'abort') controller.abort();
                const message = await pending;
                select(stream);
                await new Promise((resolve) => nativeTimeout(resolve, 0));
                window.setTimeout = nativeTimeout;
                output.push({ message, stops, ended: stream.getTracks().every((track) => track.readyState === 'ended') });
              }
              return output;
            }"""
        )
        for result in results:
            self.assertEqual(result["message"], ERROR)
            self.assertEqual(result["stops"], 1)
            self.assertTrue(result["ended"])

    async def test_abort_stops_selection_and_closes_a_late_frame(self):
        result = await self.page.evaluate(
            """async () => {
              const source = document.createElement('canvas');
              source.width = source.height = 10;
              const stream = source.captureStream(1);
              let stops = 0;
              for (const track of stream.getTracks()) {
                const stop = track.stop.bind(track);
                track.stop = () => { stops += 1; stop(); };
              }
              Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
                getDisplayMedia: () => Promise.resolve(stream),
              }});
              let produce;
              window.ImageCapture = class {
                grabFrame() { return new Promise((resolve) => { produce = resolve; }); }
              };
              const controller = new AbortController();
              const pending = window.captureWorkspaceFrame(controller.signal).catch((error) => error.message);
              while (!produce) await Promise.resolve();
              controller.abort();
              const message = await pending;
              const stoppedBeforeLateFrame = stops;
              const late = document.createElement('canvas');
              late.width = late.height = 10;
              let closed = false;
              late.close = () => { closed = true; };
              produce(late);
              await new Promise((resolve) => setTimeout(resolve, 0));
              return { message, stoppedBeforeLateFrame, closed };
            }"""
        )
        self.assertEqual(result, {"message": ERROR, "stoppedBeforeLateFrame": 1, "closed": True})

    async def test_abort_detaches_video_and_ignores_late_loadeddata(self):
        result = await self.page.evaluate(
            """async () => {
              const source = document.createElement('canvas');
              source.width = source.height = 10;
              const stream = source.captureStream(1);
              let stops = 0;
              for (const track of stream.getTracks()) {
                const stop = track.stop.bind(track);
                track.stop = () => { stops += 1; stop(); };
              }
              Object.defineProperty(window, 'ImageCapture', { configurable: true, value: undefined });
              Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
                getDisplayMedia: () => Promise.resolve(stream),
              }});
              let captureVideo = null;
              const createElement = document.createElement.bind(document);
              document.createElement = (name, ...args) => {
                const element = createElement(name, ...args);
                if (name === 'video') captureVideo = element;
                return element;
              };
              HTMLMediaElement.prototype.play = () => new Promise(() => {});
              let encodes = 0;
              const encode = HTMLCanvasElement.prototype.toDataURL;
              HTMLCanvasElement.prototype.toDataURL = function (...args) {
                encodes += 1;
                return encode.apply(this, args);
              };
              const controller = new AbortController();
              const pending = window.captureWorkspaceFrame(controller.signal).catch((error) => error.message);
              while (!captureVideo) await Promise.resolve();
              controller.abort();
              const message = await pending;
              captureVideo.dispatchEvent(new Event('loadeddata'));
              await new Promise((resolve) => setTimeout(resolve, 0));
              return {
                message, stops, encodes,
                detached: captureVideo.srcObject === null,
                ended: stream.getTracks().every((track) => track.readyState === 'ended'),
              };
            }"""
        )
        self.assertEqual(result, {
            "message": ERROR, "stops": 1, "encodes": 0, "detached": True, "ended": True,
        })
