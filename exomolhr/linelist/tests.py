import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from chem.models import Isotopologue, Molecule
from linelist.models import HRMeta
from linelist.views import process_iso_worker, reduce_for_plot


class ReduceForPlotTests(TestCase):
    def test_top_k_1_matches_bin_max_and_is_sorted(self):
        rng = np.random.default_rng(42)
        n = 5000
        df = pd.DataFrame({
            "nu": rng.uniform(10.0, 1000.0, n),
            "S": rng.uniform(1e-30, 1e-20, n),
        })
        reduced = reduce_for_plot(df, x_col="nu", y_col="S", max_points=100, top_k=1)

        self.assertLessEqual(len(reduced), 100)
        self.assertGreater(len(reduced), 0)
        self.assertTrue(reduced["nu"].is_monotonic_increasing)
        self.assertEqual(float(reduced["S"].max()), float(df["S"].max()))

    def test_top_k_gt_1_still_supported(self):
        rng = np.random.default_rng(7)
        df = pd.DataFrame({
            "nu": rng.uniform(0.0, 100.0, 1000),
            "S": rng.uniform(1e-25, 1e-20, 1000),
        })
        reduced = reduce_for_plot(df, x_col="nu", y_col="S", max_points=60, top_k=3)
        self.assertLessEqual(len(reduced), 63)
        self.assertTrue(reduced["nu"].is_monotonic_increasing)


class AsyncCalcSpecTests(TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.data_dir = self.root / "data"
        self.results_dir = self.root / "results"
        (self.data_dir / "csv").mkdir(parents=True)
        (self.data_dir / "cache").mkdir(parents=True)
        (self.data_dir / "pf").mkdir(parents=True)
        (self.data_dir / "res").mkdir(parents=True)
        (self.data_dir / "res" / "download_count.txt").write_text("0\n", encoding="utf-8")
        self.results_dir.mkdir(parents=True)

        self.mol = Molecule.objects.create(
            stoichiometric_formula="CO",
            ordinary_formula="CO",
            html="CO",
            mass=28.0,
            charge=0,
            slug="CO",
        )
        self.iso = Isotopologue.objects.create(
            stoichiometric_formula="12C16O",
            ordinary_formula="12C-16O",
            html="<sup>12</sup>C<sup>16</sup>O",
            mass=27.9949,
            charge=0,
            molecule=self.mol,
            slug="12C-16O",
        )
        self.hrmeta = HRMeta.objects.create(
            isotopologue=self.iso,
            QNs="v,J",
            data_filename="CO__12C-16O__Li2015",
            numin=1.0,
            numax=5000.0,
        )

        # Partition function
        pf_path = self.data_dir / "pf" / "12C-16O__Li2015.pf"
        pf_path.write_text("296.0 100.0\n1000.0 350.0\n", encoding="utf-8")

        # Line list CSV + Parquet cache
        df = pd.DataFrame({
            "nu": [100.0, 200.0, 300.0],
            "S": [1.2345e-20, 2.3456e-21, 5.0e-35],
            'E"': [10.0, 20.0, 30.0],
        })
        csv_path = self.data_dir / "csv" / "CO__12C-16O__Li2015.csv"
        df.to_csv(csv_path, index=False)
        df.to_parquet(self.data_dir / "cache" / "CO__12C-16O__Li2015.parquet", index=False)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_process_iso_worker_formats_S_and_writes_parquet(self):
        with override_settings(DATA_DIR=self.data_dir, RESULTS_DIR=self.results_dir, RES_DIR=self.data_dir / "res"):
            csv_path = self.data_dir / "csv" / "CO__12C-16O__Li2015.csv"
            source = pd.DataFrame({
                "nu": ["  100.000000", "  100.000000", "  100.000000", "  500.000000"],
                "S": ["1.2345E-20", "2.3456E-21", "5.0000E-35", "9.0000E-20"],
                'E"': ["   10.000000", "   20.000000", "   30.000000", "   40.000000"],
                "A": ["1.2000E-03", "2.3000E-03", "3.4000E-03", "4.5000E-03"],
                "J'": ["   1.0", "   2.0", "   3.0", "   4.0"],
                'label"': ["  NA", "  a,b", "", "  x"],
                "optional": ["NA", "", "", ""],
            })
            source.to_csv(csv_path, index=False)
            slug, out_name, nlines, smax = process_iso_worker(
                "12C-16O",
                csv_path,
                50.0,
                100.0,
                50.0,
                400.0,
                296.0,
                296.0,
                1e-30,
                "20261210000000",
                self.results_dir,
                "wn",
                50.0,
                400.0,
            )
            self.assertEqual(slug, "12C-16O")
            self.assertEqual(nlines, 2)
            self.assertAlmostEqual(float(smax) / 1e-20, 2.469)

            output_path = self.results_dir / out_name
            out_csv = pd.read_csv(output_path, dtype=str, keep_default_na=False)
            expected = source.iloc[:2].assign(S=["2.4690E-20", "4.6912E-21"])
            pd.testing.assert_frame_equal(out_csv, expected)

            plot_data = pd.read_parquet(output_path.with_suffix(".parquet"))
            self.assertEqual(plot_data["nu"].tolist(), [100.0, 100.0])

    def test_get_data_accepts_wavelength_bounds(self):
        with override_settings(DATA_DIR=self.data_dir, RESULTS_DIR=self.results_dir, RES_DIR=self.data_dir / "res"):
            response = self.client.get(
                reverse("linelist:get_data"),
                {"iso": "12C-16O", "wlmin": "50000", "wlmax": "100000", "T": "296", "Smin": "1e-30", "sync": "1"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["nlines"], "2")
            self.assertEqual(response.context["wvmin"], "50000.000000")
            self.assertEqual(response.context["wvmax"], "100000.000000")

    def test_async_get_data_polling_and_result_flow(self):
        with override_settings(DATA_DIR=self.data_dir, RESULTS_DIR=self.results_dir, RES_DIR=self.data_dir / "res"):
            client = Client()
            resp = client.get(
                reverse("linelist:get_data"),
                {"iso": "12C-16O", "wnmin": "50", "wnmax": "400", "T": "296", "Smin": "1e-30"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTemplateUsed(resp, "linelist/calculating.html")
            job_id = resp.context["job_id"]

            status_url = reverse("linelist:job_status", args=[job_id])
            for _ in range(50):
                status_resp = client.get(status_url)
                self.assertEqual(status_resp.status_code, 200)
                data = status_resp.json()
                if data["status"] == "done":
                    break
                self.assertNotEqual(data["status"], "error", msg=data.get("error"))
                time.sleep(0.05)
            else:
                self.fail("Background calculation job did not complete in time")

            result_resp = client.get(reverse("linelist:job_result", args=[job_id]))
            self.assertEqual(result_resp.status_code, 200)
            self.assertTemplateUsed(result_resp, "linelist/viewspec.html")
            self.assertEqual(result_resp.context["nlines"], "2")

            # Verify ajax_data works with the session populated by job_result
            ajax_resp = client.get(reverse("linelist:ajax_data"), {"wnmin": "50", "wnmax": "400"})
            self.assertEqual(ajax_resp.status_code, 200)
            ajax_json = ajax_resp.json()
            self.assertEqual(len(ajax_json["x__12C-16O"]), 2)

            # Verify ajax_data mode=scatter returns full zoomed points
            scatter_resp = client.get(
                reverse("linelist:ajax_data"),
                {"mode": "scatter", "wnmin": "50", "wnmax": "150"},
            )
            self.assertEqual(scatter_resp.status_code, 200)
            scatter_json = scatter_resp.json()
            iso_payload = scatter_json["isos"]["12C-16O"]
            self.assertTrue(iso_payload["full_available"])
            self.assertEqual(iso_payload["count"], 1)
            self.assertEqual(iso_payload["nu"], [100.0])
