"""Run with the configured scientific Python: python -m unittest -v test_regressions."""
import io
import math
import queue
import tempfile
import threading
import tkinter as tk
import unittest
from contextlib import contextmanager
from importlib.machinery import SourceFileLoader
from pathlib import Path
from struct import pack
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import archive_ops as ops
from app_support import query_bounds
from macs_decoder import ArchiveInput, SourceFile
from history_chart import HistoryChart

HMI = SourceFileLoader("macs_hmi", str(Path(__file__).with_name("macs_hmi.pyw"))).load_module()

class ExportTests(unittest.TestCase):
    def test_bad_milliseconds_are_scoped_to_selected_switch(self):
        seg = SimpleNamespace(start=0, end=9, path=Path("DIGHIST11.dat"))
        points = (ops.Point("bad", 0), ops.Point("ICS", 0))
        archive = ops.Archive(Path("."), "digital", (seg,), points)
        data = SimpleNamespace(tags=b"", states=bytes(8), events=(
            ops.DIGITAL_EVENT.pack(1, 1928, 0, 1, 0) + ops.DIGITAL_EVENT.pack(2, 8, 1, 1, 0)))
        args = (3000, 5000, threading.Event(), lambda *a: None)
        with patch.object(ops, "open_input"), patch.object(ops, "read_digital_archive", return_value=data), \
                patch.object(ops, "read_tag_names", return_value=("bad", "ICS")):
            self.assertEqual(ops.query_history(archive, ["ICS"], *args)[0].values, [1, 1])
            with self.assertRaisesRegex(ValueError, "bad.*1928"):
                ops.query_history(archive, ["bad"], *args)

    def test_mixed_export_keeps_missing_switch_segments_blank(self):
        a, d = ops.Point("pressure", 1000), ops.Point("ICS", 0)
        archive = ops.Archive(Path("."), "mixed", (), (a, d), (None, None))
        with patch.object(ops, "analog_export", return_value=((i, [2]) for i in (0, 1000, 2000))), \
                patch.object(ops, "digital_export", return_value=((i, [1]) for i in (0, 2000))):
            columns, rows, _ = ops.output_rows(archive, ["ICS", "pressure"], 0, 2000, 1000, False,
                                               threading.Event(), lambda *a: None)
            self.assertEqual(columns, ["timestamp", "pressure", "ICS"])
            self.assertEqual(list(rows), [(0, [2, 1]), (1000, [2, ""]), (2000, [2, 1])])

    def test_native_mixed_periods_preserve_every_timestamp(self):
        points = (ops.Point("a", 500), ops.Point("b", 700))
        segment = SimpleNamespace(start=0, end=6, path=SimpleNamespace(name="segment"))
        archive = SimpleNamespace(path=None, segments=(segment,))
        data = b"".join(pack("<fH", float(i), 0) for i in range(14))
        data += b"".join(pack("<fH", float(i), 0) for i in range(10))
        class Files:
            def open(self, _):
                return io.BytesIO(data)
            @contextmanager
            def buffer(self, stream, entry, check):
                check()
                yield stream.getvalue()
        @contextmanager
        def open_input(_):
            yield Files()
        with patch.object(ops, "open_input", open_input), patch.object(
                ops, "analog_groups", return_value=[(500, [(0, 0)]), (700, [(1, 84)])]):
            rows = list(ops.analog_export(archive, points, 0, 6999, None, False, threading.Event()))
        for col, period in enumerate((500, 700)):
            self.assertEqual([t for t, values in rows if values[col] != ""], list(range(0, 7000, period)))

    def test_digital_baseline_and_same_timestamp_event_order(self):
        points = (ops.Point("switch", 0),)
        segment = SimpleNamespace(start=0, end=9)
        with patch.object(ops, "digital_data", return_value=(
                [(segment, [0])], [(1000, 0, 1), (2000, 0, 0), (2000, 0, 1), (2500, 0, 0)])):
            rows = list(ops.digital_export(None, points, 2000, 3000, None, threading.Event(), lambda *a: None))
        self.assertEqual(rows, [(2000, ("switch", "snapshot", 1)),
                                (2000, ("switch", "change", 0)),
                                (2000, ("switch", "change", 1)),
                                (2500, ("switch", "change", 0))])

    def test_cross_midnight_and_explicit_dates(self):
        bounds = query_bounds("2026-11-23", "23:59:00", "00:01:00", HMI.text_input_clock, HMI.timestamp_ms)
        self.assertEqual(bounds[1] - bounds[0], 120000)
        explicit = query_bounds("2026-11-23", "23:59:00", "2026-11-24 00:01:00", HMI.text_input_clock, HMI.timestamp_ms)
        self.assertEqual(bounds, explicit)

    def test_size_estimate_includes_quality_columns(self):
        archive = SimpleNamespace(kind="analog", points=(ops.Point("a", 1000),),
                                  segments=(SimpleNamespace(start=0, end=9),))
        rows, cols, cells, size = ops.export_estimate(archive, ("a",), 0, 9999, 1000, True)
        self.assertEqual((rows, cols, cells), (10, 3, 30))
        self.assertGreater(size, 0)

    def test_empty_member_has_readable_error(self):
        files = ArchiveInput(Path("."))
        with self.assertRaisesRegex(ValueError, "为空"):
            with files.buffer(io.BytesIO(), SourceFile("empty", "empty", 0)):
                pass

class UiTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.geometry("1000x750")
    def tearDown(self):
        if self.root.winfo_exists():
            for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.tk.call("after", "cancel", timer)
            self.root.destroy()

    def test_callback_error_then_next_job_can_complete(self):
        app = HMI.App(self.root, Path("missing.zip"))
        completed = []
        app.cancel = threading.Event()
        def fail(_):
            raise RuntimeError("completion failure")
        app.jobs.put(("success", fail, None))
        with patch.object(HMI.messagebox, "showerror") as show:
            app.poll()
            self.assertEqual(show.call_count, 1)
        app.run_job("next", lambda cancel, report: 42, completed.append)
        import time
        deadline = time.monotonic() + 3
        while not completed and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.01)
        self.assertEqual(completed, [42])
        self.assertIsNone(app.cancel)

    def test_cache_preserves_peak_and_missing_interval(self):
        from archive_ops import Trace
        values = [0.0] * 20000
        values[1234] = 100.0
        values[14000] = -200.0
        values[10000] = None
        chart = HistoryChart(self.root)
        chart.pack(fill="both", expand=True)
        self.root.update()
        chart.show([Trace("test", 1000, list(range(0, 20000000, 1000)), values)], 0, 19999000)
        for level in chart.levels[0]:
            points = [item for run in level for item in run]
            self.assertIn((1234000, 100.0), points)
            self.assertIn((14000000, -200.0), points)
            self.assertEqual(len(level), 2)


    def test_history_layouts_and_independent_overlay_scales(self):
        from archive_ops import Trace
        from history_chart import HistoricalPlot
        chart = HistoricalPlot(self.root, 16)
        chart.pack(fill="both", expand=True)
        self.root.update()
        traces = [Trace(f"TAG{n}.AV", 1000, [0, 1000, 2000], [10, 11, 9] if n % 2 == 0
                        else [1000, 3000, -1000]) for n in range(16)]
        chart.show(traces[:4], 0, 2000)
        self.assertEqual(len(chart.panels), 4)
        self.assertEqual(len({r[0] for r in chart.panels}), 2)
        self.assertEqual(len({r[2] for r in chart.panels}), 2)
        chart.show(traces, 0, 2000)
        self.assertEqual(len({r[0] for r in chart.panels}), 4)
        self.assertEqual(len({r[2] for r in chart.panels}), 4)
        chart.view = (500, 1500)
        with patch.object(chart, "curve_coordinates", wraps=chart.curve_coordinates) as project:
            chart.set_overlay(True)
            first, second = (args.args for args in project.call_args_list[:2])
            self.assertEqual(chart.curve_coordinates(*first), chart.curve_coordinates(*second))
        self.assertEqual(chart.view, (500, 1500))
        self.assertEqual(len(chart.panels), 1)
        self.assertEqual(len(chart.legend), 16)
        self.assertEqual(len(chart.find_withtag("overlay-curves")), 1)
        self.assertFalse(chart.find_withtag("curve"))
        x0, x1, top, bottom = chart.panels[0]
        motion = SimpleNamespace(x=(x0 + x1) / 2, y=(top + bottom) / 2)
        chart.schedule_motion(SimpleNamespace(x=x0, y=motion.y))
        timer = chart.cursor_pending
        chart.schedule_motion(motion)
        self.assertEqual(chart.cursor_pending, timer)
        self.assertIs(chart.cursor_event, motion)
        chart.after_cancel(timer)
        chart.update_cursor()
        labels = {chart.itemcget(item, "text") for item in chart.find_withtag("ruler")
                  if chart.type(item) == "text"}
        self.assertTrue({"11", "3000"}.issubset(labels))


    def test_saved_query_outside_archive_is_reset(self):
        from archive_ops import Archive, Point
        from macs_decoder import Segment, SourceFile
        source = Path("beiyi_test.zip").resolve()
        app = HMI.App(self.root, Path("missing.zip"))
        start = HMI.timestamp_ms(__import__("datetime").date(2026,11,26),HMI.text_input_clock("00:00:00"))
        archive = Archive(source,"analog",
                          (Segment(start//1000,start//1000+599,SourceFile("sample","sample",1)),),
                          (Point("TAG.AV",2500,"test"),))
        with patch.dict(HMI.STATE, {"source":str(source),"day":"2026-05-01",
                                   "start":"00:00:00","end":"1:00:00"}, clear=True):
            app.loaded_source(archive)
        self.assertEqual(app.day.get(),"2026-11-26")
        self.assertEqual(app.start.get(),"00:00:00")
        self.assertEqual(app.end.get(),"00:09:59")


class IdentificationOffsetTests(unittest.TestCase):
    def make_data(self, gain_sign=1):
        import numpy as np
        rng = np.random.default_rng(730)
        count = 1800
        u = 100.0 + np.repeat(rng.uniform(-15, 15, size=60), 30)
        y = np.empty(count)
        a, b = 0.97, gain_sign * 0.045
        c = (1-a)*350.0 - b*100.0
        y[0] = 340.0
        for k in range(1, count):
            y[k] = a*y[k-1]+b*u[max(0,k-8)]+c
        return u, y, a, b, c

    def test_intercept_and_transfer_invariant_to_unit_origin(self):
        import numpy as np
        from identification import identify, Settings
        u, y, a, b, c = self.make_data()
        args = (1000, Settings(1,7,1000,True), threading.Event(), lambda *args:None)
        times = np.arange(len(y))*1000
        result = identify(times,u,y,*args,first=8)
        shifted = identify(times,u+10000,y+1000,*args,first=8)
        np.testing.assert_allclose(result.a,[a],rtol=1e-5,atol=1e-7)
        np.testing.assert_allclose(result.b,[b],rtol=1e-5,atol=1e-7)
        self.assertAlmostEqual(result.c,c,places=4)
        np.testing.assert_allclose(result.a,shifted.a,rtol=1e-6,atol=1e-8)
        np.testing.assert_allclose(result.b,shifted.b,rtol=1e-6,atol=1e-8)
        self.assertAlmostEqual(shifted.c,result.c+(1-result.a.sum())*1000-result.b.sum()*10000,places=4)
        np.testing.assert_allclose(shifted.estimate,result.estimate+1000,atol=1e-5)

    def test_boundary_seed_can_escape_and_recover_negative_gain(self):
        import numpy as np
        from identification import refine_first_order
        for sign in (1,-1):
            u,y,a,b,c = self.make_data(sign)
            seed = np.array([0.999999, -0.001, 0.01])
            fitted = refine_first_order(u,y,seed,7,threading.Event(),8)
            np.testing.assert_allclose(fitted,[a,b,c],rtol=1e-4,atol=1e-5)


class SamplingDecoderTests(unittest.TestCase):
    def source(self, code=5, samples=240):
        from struct import pack_into
        from macs_decoder import ANALOG_PERIOD, ANALOG_BLOCK, SourceFile, Segment
        table = 48
        block = table + 14 + ANALOG_PERIOD.size
        names = block + ANALOG_BLOCK.size
        data_offset = names + 42
        data_size = samples * 6
        data = bytearray(data_offset + data_size + 4)
        data[:8] = bytes((77,65,67,83,3,0,0,0))
        pack_into("<4I", data, 32, table, 0, data_offset, data_size)
        pack_into("<4H", data, table+4, 1, 0, 0, ANALOG_PERIOD.size)
        ANALOG_PERIOD.pack_into(data, table+14, code, 1, samples, block-table, 0)
        ANALOG_BLOCK.pack_into(data, block, 0, 1, 0, 0, names-table, 0, 0, 0)
        data[names:names+3] = b"TAG"
        data[names+32:names+34] = b"AV"
        pack_into("<H", data, names+40, 1)
        return io.BytesIO(data), Segment(1000,1599,SourceFile("sample.dat","sample.dat",len(data)))

    def test_half_second_multiple_is_decoded_in_milliseconds(self):
        from macs_decoder import read_analog_groups
        stream, segment = self.source()
        groups = read_analog_groups(stream, segment)
        self.assertEqual(groups[0].period_ms,2500)
        self.assertEqual(groups[0].samples,240)
        self.assertEqual(groups[0].tags,("TAG.AV",))

    def test_bad_duration_still_rejected(self):
        from macs_decoder import read_analog_groups
        stream, segment = self.source(samples=239)
        with self.assertRaisesRegex(ValueError,"时间跨度不符"):
            read_analog_groups(stream, segment)

    def test_one_digit_hour_and_milliseconds(self):
        self.assertEqual(HMI.text_input_clock("1:00:00"),HMI.text_input_clock("01:00:00"))
        self.assertEqual(HMI.text_input_clock("1:00:00.500"),HMI.text_input_clock("01:00:00.500"))


class ArchiveDateTests(unittest.TestCase):
    def archive(self, folder):
        from archive_ops import Archive, Point
        from macs_decoder import Segment, SourceFile
        start=HMI.timestamp_ms(__import__("datetime").date(2026,11,24),HMI.text_input_clock("00:00:00"))
        return Archive(folder/"20261124.zip","analog",
                       (Segment(start//1000,start//1000+86399,SourceFile("sample","sample",1)),),
                       (Point("AMCCS100.AV",4000),))
    def test_wrong_date_reports_actual_and_requested_dates(self):
        import archive_ops
        with tempfile.TemporaryDirectory() as folder:
            a=self.archive(Path(folder))
            start=a.segments[0].start*1000+86400000
            with self.assertRaises(ValueError) as error:
                archive_ops.archive_for_period(a,("AMCCS100.AV",),start,start+1000,threading.Event())
            self.assertIn("2026-11-24",str(error.exception))
            self.assertIn("2026-11-25",str(error.exception))
    def test_matching_sibling_archive_is_resolved_by_timestamp(self):
        import archive_ops
        from macs_decoder import Segment
        with tempfile.TemporaryDirectory() as folder:
            folder=Path(folder);a=self.archive(folder)
            sibling=folder/"20261125.zip";sibling.touch()
            start=a.segments[0].start*1000+86400000
            replacement=a._replace(path=sibling,segments=(Segment(start//1000,start//1000+86399,a.segments[0].path),))
            with patch.object(archive_ops,"open_archive",return_value=replacement) as loader:
                actual=archive_ops.archive_for_period(a,("AMCCS100.AV",),start,start+1000,threading.Event())
            self.assertEqual(actual.path,sibling)
            loader.assert_called_once_with(sibling,"analog")
    def test_missing_tag_does_not_switch_to_another_variable(self):
        import archive_ops
        from macs_decoder import Segment
        with tempfile.TemporaryDirectory() as folder:
            folder=Path(folder);a=self.archive(folder)
            sibling=folder/"20261125.zip";sibling.touch()
            start=a.segments[0].start*1000+86400000
            replacement=a._replace(path=sibling,segments=(Segment(start//1000,start//1000+86399,a.segments[0].path),),points=())
            with patch.object(archive_ops,"open_archive",return_value=replacement):
                with self.assertRaises(ValueError):
                    archive_ops.archive_for_period(a,("AMCCS100.AV",),start,start+1000,threading.Event())


class GainDirectionTests(unittest.TestCase):
    def fit(self, ar, taps, direction, delay=7, check=True):
        import numpy as np
        from scipy.signal import lfilter
        from identification import Settings, identify

        rng = np.random.default_rng(1501)
        source = rng.normal(size=1400)
        forcing = np.r_[np.zeros(7), source[:-7]]
        output = 358 + lfilter(np.r_[0, taps], np.r_[1, -np.asarray(ar)], forcing)
        return identify(np.arange(len(source)) * 1000, source, output, 1000,
                        Settings(len(ar), delay, 1000, check, direction),
                        threading.Event(), lambda *args: None, first=120, max_delay=32)

    def test_direction_is_applied_to_manual_and_automatic_lag(self):
        for sign in (-1, 1):
            for delay in (7, None):
                with self.subTest(sign=sign, delay=delay):
                    result = self.fit([0.86], [0.2 * sign], sign, delay)
                    self.assertEqual(result.delay, 7)
                    self.assertGreater(sign * result.b.sum(), 0)
                    self.assertAlmostEqual(result.b[0], sign * 0.2, places=5)
                    self.assertEqual(result.gain_sign, sign)

    def test_higher_order_direction_applies_to_dc_gain(self):
        result = self.fit([1.15, -0.31], [0.3, -0.52], -1)
        self.assertGreater(result.b[0], 0)
        self.assertLess(result.b.sum() / (1 - result.a.sum()), 0)

    def test_opposite_direction_zero_solution_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "未辨识出有效的负增益"):
            self.fit([0.86], [0.2], -1, check=False)


class RawIdentificationTests(unittest.TestCase):
    def test_unchecked_unrestricted_preserves_recursive_pole(self):
        import numpy as np
        from identification import Settings, identify, offset_diagnostics

        rng = np.random.default_rng(396)
        inputs = rng.uniform(-1, 1, size=100)
        output = rng.uniform(20, 30, size=100)
        times = np.arange(len(inputs)) * 1000
        for pole in (1.02, 1.0, -0.5):
            with self.subTest(pole=pole):
                theta = np.array([pole, 0.1, 0.03])
                with patch("identification.robust_recursive_fit", return_value=(theta, 0.5, (None, None), 0)):
                    result = identify(times, inputs, output, 1000, Settings(delay=0, simulation_check=False),
                                      threading.Event(), lambda *args: None, first=1)
                self.assertEqual(result.a[0], pole)
                np.testing.assert_allclose(result.estimate,
                                           result.a[0] * np.r_[output[0], result.estimate[:-1]]
                                           + result.b[0] * inputs[:-1] + result.c)
                if pole >= 1:
                    self.assertIsNone(result.continuous)
                    self.assertIn("缺少渐近稳定性", offset_diagnostics(result))
                else:
                    self.assertIn("差分截距", offset_diagnostics(result))


class MixedRateIdentificationTests(unittest.TestCase):
    def test_one_second_model_uses_only_four_second_observations(self):
        import numpy as np
        from identification import Settings, identify_mixed_first_order
        rng = np.random.default_rng(42)
        count = 900
        u = rng.normal(100.0, 20.0, count)
        y = np.full(count, 20.0)
        a, b, c, lag = 0.94, -0.07, 8.0, 7
        for k in range(lag + 1, count):
            y[k] = a * y[k - 1] + b * u[k - lag - 1] + c
        sparse = np.full(count, np.nan)
        sparse[::4] = y[::4]
        sparse[300] = np.nan
        for delay, check in ((lag, False), (None, True)):
            with self.subTest(delay=delay):
                result = identify_mixed_first_order(
                    np.arange(count) * 1000, u, sparse, 1000, 4,
                    Settings(delay=delay, interval_ms=1000, gain_sign=-1, simulation_check=check),
                    threading.Event(), lambda *_: None, first=40, max_delay=50)
                self.assertEqual(result.delay, lag)
                self.assertAlmostEqual(result.a[0], a, places=5)
                self.assertAlmostEqual(result.b[0], b, places=5)
                self.assertAlmostEqual(result.c, c, places=4)
                self.assertEqual(result.interval_ms, 1000)
                self.assertEqual(result.measurement_stride, 4)
                self.assertEqual(result.continuous.delay_s, 7)
                self.assertEqual(result.metrics.count, int(np.isfinite(sparse[40:]).sum()))
                np.testing.assert_allclose(result.estimate, y[40:], atol=1e-4)
                self.assertTrue(np.isnan(result.actual[1]))
                self.assertTrue(np.isnan(result.actual[300 - 40]))


class CalibrationFeasibilityTests(unittest.TestCase):
    def test_zero_gain_calibration_rejects_clipped_recursive_fallback(self):
        import numpy as np
        from identification import Settings, identify

        rng = np.random.default_rng(84)
        u, y = rng.normal(size=(2, 300))
        times = np.arange(len(u)) * 1000
        with patch("identification.robust_recursive_fit",
                   return_value=(np.array([1.001, -0.001, 0.0]), 0.5, (None, None), 0)), \
             patch("identification.constrain_first_order", return_value=np.array([0.999999, -0.001, 0.0])), \
             patch("identification.refine_first_order", return_value=np.array([0.99, 0.0, 0.01])):
            with self.assertRaisesRegex(ValueError, "未能辨识出有效的负增益"):
                identify(times, u, y, 1000, Settings(delay=30, gain_sign=-1),
                         threading.Event(), lambda *args: None, first=31)

class MultiDayStitchTests(unittest.TestCase):
    def make_day(self, folder, day_str, day_start_s, points):
        from archive_ops import Archive
        from macs_decoder import Segment, SourceFile
        path = folder / f"{day_str}.zip"
        path.touch()
        return Archive(path, "analog",
                       (Segment(day_start_s, day_start_s + 86399, SourceFile(f"{day_str}.dat", f"{day_str}.dat", 1)),),
                       points)

    def test_cross_day_stitches_consecutive_archives_and_exports_continuously(self):
        from datetime import date
        d1_start = HMI.timestamp_ms(date(2026, 11, 24), HMI.text_input_clock("00:00:00")) // 1000
        d2_start = d1_start + 86400
        points = (ops.Point("A.AV", 1000, "主汽压"),)
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            a1 = self.make_day(folder, "20261124", d1_start, points)
            a2 = self.make_day(folder, "20261125", d2_start, points)
            q_start = (d1_start + 86398) * 1000
            q_end = (d2_start + 1) * 1000
            with patch.object(ops, "open_archive", return_value=a2) as loader:
                stitched = ops.archive_for_period(a1, ("A.AV",), q_start, q_end, threading.Event())
            loader.assert_called_once_with(a2.path, "analog")
            self.assertEqual(len(stitched.parts), 2)
            self.assertEqual(len(stitched.segments), 2)
            self.assertEqual(ops.archive_label(stitched), "20261124.zip + 20261125.zip")

            # Verify analog_export iterates both parts in chronological order.
            day_data = {
                a1.path: b"".join(pack("<fH", float(i), 0) for i in range(86400)),
                a2.path: b"".join(pack("<fH", float(100000 + i), 0) for i in range(86400)),
            }
            @contextmanager
            def fake_open(path):
                class Files:
                    def open(self, _):
                        return io.BytesIO(day_data[path])
                    @contextmanager
                    def buffer(self, stream, entry, check):
                        check()
                        yield stream.getvalue()
                yield Files()

            with patch.object(ops, "open_input", fake_open), \
                 patch.object(ops, "analog_groups", return_value=[(1000, [(0, 0)])]):
                rows = list(ops.analog_export(stitched, points, q_start, q_end, 1000, False, threading.Event()))
                traces = ops.query_history(stitched, ("A.AV",), q_start, q_end, threading.Event(), lambda *_: None)
            self.assertEqual([stamp for stamp, _ in rows], [q_start, q_start + 1000, q_start + 2000, q_end])
            self.assertEqual([vals[0] for _, vals in rows], ["86398", "86399", "100000", "100001"])
            self.assertEqual(traces[0].times, [q_start, q_start + 1000, q_start + 2000, q_end])
            self.assertEqual(traces[0].values, [86398.0, 86399.0, 100000.0, 100001.0])

    def test_cross_day_reports_missing_archive_filename(self):
        from datetime import date
        d1_start = HMI.timestamp_ms(date(2026, 11, 24), HMI.text_input_clock("00:00:00")) // 1000
        points = (ops.Point("A.AV", 1000),)
        with tempfile.TemporaryDirectory() as folder:
            a1 = self.make_day(Path(folder), "20261124", d1_start, points)
            q_start = (d1_start + 86000) * 1000
            q_end = (d1_start + 86400 + 600) * 1000
            with self.assertRaisesRegex(ValueError, "20261125\\.zip"):
                ops.archive_for_period(a1, ("A.AV",), q_start, q_end, threading.Event())


class WorkflowLinkageTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.geometry("1100x780")

    def tearDown(self):
        if self.root.winfo_exists():
            for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
                self.root.tk.call("after", "cancel", timer)
            self.root.destroy()

    def test_chart_zoom_sync_point_groups_and_send_to_identification(self):
        from datetime import date
        from archive_ops import Archive, Point
        from macs_decoder import Segment, SourceFile

        with patch.object(HMI, "load_point_groups", return_value={}), \
             patch.object(HMI, "save_point_groups") as saver:
            app = HMI.App(self.root, Path("missing.zip"))
            start_s = HMI.timestamp_ms(date(2026, 11, 24), HMI.text_input_clock("00:00:00")) // 1000
            archive = Archive(
                Path("20261124.zip").resolve(), "analog",
                (Segment(start_s, start_s + 86399, SourceFile("s", "s", 1)),),
                (Point("COAL.AV", 1000, "给煤量"), Point("TEMP.AV", 4000, "主汽温"), Point("LOAD.AV", 1000, "负荷")),
            )
            app.loaded_source(archive)

            # 1. Save and re-apply a point group.
            app.toggle_row("0")  # COAL.AV
            app.toggle_row("1")  # TEMP.AV
            with patch.object(HMI.simpledialog, "askstring", return_value="主汽温组"):
                app.save_point_group()
            saver.assert_called_once()
            self.assertEqual(app.point_groups["主汽温组"], ["COAL.AV", "TEMP.AV"])

            app.clear_points()
            self.assertEqual(app.selected, set())
            app.apply_point_group("主汽温组")
            self.assertEqual(app.selected, {"COAL.AV", "TEMP.AV"})
            self.assertEqual(app.selected_order, ["COAL.AV", "TEMP.AV"])

            # 2. Chart zoom range sync (including cross-day view).
            zoom_start = HMI.timestamp_ms(date(2026, 11, 24), HMI.text_input_clock("23:30:00"))
            zoom_end = HMI.timestamp_ms(date(2026, 11, 25), HMI.text_input_clock("00:15:00"))
            app.chart.home = (start_s * 1000, (start_s + 86399) * 1000)
            app.chart.view = (zoom_start, zoom_end)
            app.apply_chart_range()
            self.assertEqual(app.day.get(), "2026-11-24")
            self.assertEqual(app.start.get(), "23:30:00")
            self.assertEqual(app.end.get(), "2026-11-25 00:15:00")

            # 3. Cross-tab send to identification + swap x/y + identification chart zoom sync.
            app.send_to_identification()
            self.assertEqual(app.identification.input_point.name, "COAL.AV")
            self.assertEqual(app.identification.output_point.name, "TEMP.AV")
            self.assertEqual(app.identification.day.get(), "2026-11-24")
            self.assertEqual(app.identification.start.get(), "23:30:00")
            self.assertEqual(app.identification.end.get(), "2026-11-25 00:15:00")
            self.assertEqual(app.tabs.select(), str(app.identification))

            app.identification.swap_points()
            self.assertEqual(app.identification.input_point.name, "TEMP.AV")
            self.assertEqual(app.identification.output_point.name, "COAL.AV")

            id_start = HMI.timestamp_ms(date(2026, 11, 24), HMI.text_input_clock("23:40:00"))
            id_end = HMI.timestamp_ms(date(2026, 11, 24), HMI.text_input_clock("23:55:00"))
            app.identification.chart.view = (id_start, id_end)
            app.identification.apply_chart_range()
            self.assertEqual(app.identification.start.get(), "23:40:00")
            self.assertEqual(app.identification.end.get(), "23:55:00")

    def test_multi_zip_selection_loads_stitched_archive(self):
        from datetime import date
        from archive_ops import Archive, Point
        from macs_decoder import Segment, SourceFile

        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            p1, p2 = (folder / "20261124.zip").resolve(), (folder / "20261125.zip").resolve()
            p1.touch(); p2.touch()
            d1_s = HMI.timestamp_ms(date(2026, 11, 24), HMI.text_input_clock("00:00:00")) // 1000
            d2_s = d1_s + 86400
            a1 = Archive(p1, "analog", (Segment(d1_s, d1_s + 86399, SourceFile("a", "a", 1)),),
                         (Point("A.AV", 1000, "主汽压"), Point("ONLY1.AV", 1000)))
            a2 = Archive(p2, "analog", (Segment(d2_s, d2_s + 86399, SourceFile("b", "b", 1)),),
                         (Point("A.AV", 1000, "主汽压"), Point("ONLY2.AV", 1000)))

            app = HMI.App(self.root, Path("missing.zip"))
            with patch.object(HMI.filedialog, "askopenfilenames", return_value=(str(p2), str(p1))), \
                 patch.object(HMI, "open_archive", side_effect=lambda path, kind: a1 if path == p1 else a2):
                app.choose_zip()
                import time
                deadline = time.monotonic() + 3
                while app.archive is None and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(0.01)
            self.assertIsNotNone(app.archive)
            self.assertEqual(len(app.archive.parts), 2)
            self.assertEqual([p.name for p in app.archive.points], ["A.AV"])
            self.assertEqual(app.day.get(), "2026-11-24")
            self.assertEqual(app.end.get(), "2026-11-25 23:59:59")
            self.assertIn("跨天拼接", app.source_info.get())
            self.assertIs(app.current_archive(), app.archive)


if __name__ == "__main__":
    unittest.main()
