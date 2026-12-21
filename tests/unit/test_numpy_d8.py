"""The numpy_d8 terrain engine against values of the v2 numpy engine and of Whitebox."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from hydromodpy.errors import TerrainError
from hydromodpy.terrain.dem import Raster
from hydromodpy.terrain.engine import NODATA
from hydromodpy.terrain.numpy_d8 import ENGINE, TERRAIN_ENGINES

NOTES = Path("/home/bb/Documents/HydroModPy-hors-depot/notes/reecriture-cible-2026-12-21")
FROZEN = Path("/home/bb/.cache/hmp-frozen/74654eb1d")
ORACLE = NOTES / "oracle/cases/projects/example_00_numpy_d8/aber_example_00/products.npz"
DEM_FILE = FROZEN / "examples/data/dem/regional_dem_aber.tif"

SMALL_TRANSFORM = (25.0, 0.0, 1000.0, 0.0, -25.0, 2000.0)
CHAIN_TRANSFORM = (10.0, 0.0, 1000.0, 0.0, -10.0, 2000.0)

# Reference values.
SMALL_DEM = np.array(
    [
        [50.0, 50.1, 49.0, 46.6, 45.8, 44.6, 44.5, 43.0, 42.6],
        [46.5, 48.3, 45.9, 45.5, 43.9, 42.7, 42.4, 41.7, 39.8],
        [45.9, 45.5, 43.3, 41.8, 42.3, 40.5, 38.5, 38.3, 37.6],
        [43.0, 41.8, 42.0, 30.0, 30.0, 30.0, 38.3, 37.6, 35.8],
        [42.4, 41.8, 39.8, 30.0, 30.0, 30.0, 36.9, 34.0, 33.5],
        [39.3, 37.6, 38.1, 37.4, 35.4, 36.1, 34.7, 33.5, 32.3],
        [38.8, 35.9, np.nan, 35.5, 32.6, 33.3, 31.8, 31.6, 29.6],
        [36.0, 35.3, 33.3, 33.5, 31.9, 31.4, 29.6, 29.9, 28.5],
    ]
)
SMALL_FILL = np.array(
    [
        [
            50.0,
            50.099998474121094,
            49.0,
            46.599998474121094,
            45.79999923706055,
            44.599998474121094,
            44.5,
            43.0,
            42.599998474121094,
        ],
        [
            46.5,
            48.29999923706055,
            45.900001525878906,
            45.5,
            43.900001525878906,
            42.70000076293945,
            42.400001525878906,
            41.70000076293945,
            39.79999923706055,
        ],
        [
            45.900001525878906,
            45.5,
            43.29999923706055,
            41.79999923706055,
            42.29999923706055,
            40.5,
            38.5,
            38.29999923706055,
            37.599998474121094,
        ],
        [
            43.0,
            41.79999923706055,
            42.0,
            34.70001220703125,
            34.700008392333984,
            34.700008392333984,
            38.29999923706055,
            37.599998474121094,
            35.79999923706055,
        ],
        [
            42.400001525878906,
            41.79999923706055,
            39.79999923706055,
            34.70001220703125,
            34.700008392333984,
            34.70000457763672,
            36.900001525878906,
            34.0,
            33.5,
        ],
        [
            39.29999923706055,
            37.599998474121094,
            38.099998474121094,
            37.400001525878906,
            35.400001525878906,
            36.099998474121094,
            34.70000076293945,
            33.5,
            32.29999923706055,
        ],
        [
            38.79999923706055,
            35.900001525878906,
            np.nan,
            35.5,
            32.599998474121094,
            33.29999923706055,
            31.799999237060547,
            31.600000381469727,
            29.600000381469727,
        ],
        [
            36.0,
            35.29999923706055,
            33.29999923706055,
            33.5,
            31.899999618530273,
            31.399999618530273,
            29.600000381469727,
            29.899999618530273,
            28.5,
        ],
    ]
)
SMALL_POINTER = np.array(
    [
        [8, 4, 8, 4, 4, 8, 8, 4, 8],
        [4, 4, 4, 8, 4, 4, 8, 8, 8],
        [8, 8, 4, 8, 8, 8, 16, 4, 8],
        [2, 4, 2, 2, 4, 8, 32, 8, 8],
        [4, 8, 2, 2, 2, 4, 2, 4, 8],
        [4, 8, 1, 4, 8, 4, 8, 4, 8],
        [2, 4, -32768, 2, 4, 4, 8, 4, 8],
        [2, 2, 0, 2, 2, 2, 0, 2, 0],
    ]
)
SMALL_COUNTS = np.array(
    [
        [1, 1, 1, 1, 1, 1, 1, 1, 1],
        [2, 1, 3, 1, 2, 3, 2, 1, 3],
        [1, 3, 2, 5, 1, 3, 6, 2, 4],
        [2, 6, 1, 9, 11, 11, 1, 1, 7],
        [1, 1, 7, 9, 10, 33, 1, 3, 8],
        [1, 3, 1, 1, 1, 1, 34, 1, 12],
        [1, 6, -32768, 1, 4, 1, 36, 1, 14],
        [1, 2, 9, 1, 2, 7, 45, 1, 17],
    ]
)
SMALL_LN = np.array(
    [
        [
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
        ],
        [
            6.9314718246459961e-01,
            0.0000000000000000e00,
            1.0986123085021973e00,
            0.0000000000000000e00,
            6.9314718246459961e-01,
            1.0986123085021973e00,
            6.9314718246459961e-01,
            0.0000000000000000e00,
            1.0986123085021973e00,
        ],
        [
            0.0000000000000000e00,
            1.0986123085021973e00,
            6.9314718246459961e-01,
            1.6094379425048828e00,
            0.0000000000000000e00,
            1.0986123085021973e00,
            1.7917594909667969e00,
            6.9314718246459961e-01,
            1.3862943649291992e00,
        ],
        [
            6.9314718246459961e-01,
            1.7917594909667969e00,
            0.0000000000000000e00,
            2.1972246170043945e00,
            2.3978953361511230e00,
            2.3978953361511230e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            1.9459100961685181e00,
        ],
        [
            0.0000000000000000e00,
            0.0000000000000000e00,
            1.9459100961685181e00,
            2.1972246170043945e00,
            2.3025851249694824e00,
            3.4965076446533203e00,
            0.0000000000000000e00,
            1.0986123085021973e00,
            2.0794415473937988e00,
        ],
        [
            0.0000000000000000e00,
            1.0986123085021973e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            0.0000000000000000e00,
            3.5263605117797852e00,
            0.0000000000000000e00,
            2.4849066734313965e00,
        ],
        [
            0.0000000000000000e00,
            1.7917594909667969e00,
            -3.2768000000000000e04,
            0.0000000000000000e00,
            1.3862943649291992e00,
            0.0000000000000000e00,
            3.5835189819335938e00,
            0.0000000000000000e00,
            2.6390573978424072e00,
        ],
        [
            0.0000000000000000e00,
            6.9314718246459961e-01,
            2.1972246170043945e00,
            0.0000000000000000e00,
            6.9314718246459961e-01,
            1.9459100961685181e00,
            3.8066625595092773e00,
            0.0000000000000000e00,
            2.8332133293151855e00,
        ],
    ]
)
SMALL_STREAMS = np.array(
    [
        [-32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, 1, -32768, -32768, 1, -32768, 1],
        [-32768, 1, -32768, 1, 1, 1, -32768, -32768, 1],
        [-32768, -32768, 1, 1, 1, 1, -32768, -32768, 1],
        [-32768, -32768, -32768, -32768, -32768, -32768, 1, -32768, 1],
        [-32768, 1, -32768, -32768, 1, -32768, 1, -32768, 1],
        [-32768, -32768, 1, -32768, -32768, 1, 1, -32768, 1],
    ]
)
SMALL_SNAPS = [
    (
        (1112.5, 1912.5),
        60.0,
        (1137.5, 1887.5),
        33,
        [
            0,
            1,
            2,
            3,
            4,
            5,
            6,
            9,
            10,
            11,
            12,
            13,
            14,
            15,
            18,
            19,
            20,
            21,
            22,
            23,
            24,
            27,
            28,
            29,
            30,
            31,
            32,
            33,
            38,
            39,
            40,
            41,
            47,
        ],
    ),
    ((1012.5, 1987.5), 100.0, (1062.5, 1962.5), 3, [1, 2, 11]),
    (
        (1157.5, 1870.0),
        50.0,
        (1162.5, 1837.5),
        36,
        [
            0,
            1,
            2,
            3,
            4,
            5,
            6,
            9,
            10,
            11,
            12,
            13,
            14,
            15,
            18,
            19,
            20,
            21,
            22,
            23,
            24,
            27,
            28,
            29,
            30,
            31,
            32,
            33,
            38,
            39,
            40,
            41,
            47,
            50,
            51,
            60,
        ],
    ),
]
SMALL_JENSON = [
    ((1112.5, 1912.5), 100.0, (1112.5, 1912.5), [1, 2, 10, 11, 12, 20, 21, 22, 29, 30, 31]),
]
CHAIN_DEM = np.array(
    [
        [
            100.61227573641555,
            98.23330049060574,
            98.12542965401774,
            96.82966911816162,
            95.86420521236687,
            94.93532085107307,
            93.39400416125582,
            92.93042028670675,
            91.74043607711752,
            91.99689985499346,
            90.06773598396838,
            88.89421076169752,
        ],
        [
            97.9156137745546,
            96.79958609616732,
            95.68345483463847,
            94.8827597068296,
            94.14458361655204,
            92.92843391802799,
            92.28732761088793,
            90.94005936128002,
            90.007277869523,
            89.46374625536384,
            88.1635316568063,
            86.8484313793158,
        ],
        [
            95.94514830762068,
            95.16215753952645,
            94.58052641022965,
            92.91911390179743,
            91.92693239627627,
            91.30069408038271,
            89.73406201705183,
            88.91248393026804,
            88.26476169023695,
            87.17410500485727,
            86.02745501098471,
            85.20103130644854,
        ],
        [
            93.15155130794687,
            93.30639204525002,
            91.71210657205756,
            90.4994140472032,
            90.0829337278563,
            89.21016346560482,
            87.86656976329516,
            86.67707824796976,
            86.00783745006021,
            84.98417580752714,
            84.42167944980542,
            83.2242223962438,
        ],
        [
            92.05814469387938,
            91.3334899615672,
            89.93834308502827,
            88.72223012790549,
            88.17521749330757,
            87.17476152559671,
            85.93555132666194,
            84.76515742661081,
            84.06874617156397,
            82.2518317164626,
            82.20703743104885,
            81.14741047822349,
        ],
        [
            89.50834285683285,
            89.01840605295145,
            87.71077010093762,
            87.22716631342745,
            85.38974981796697,
            84.72565163860162,
            84.21287399632261,
            83.34692031452964,
            81.35259838596214,
            80.85058804657461,
            80.09840602776278,
            78.81723515861503,
        ],
        [
            88.47719206939695,
            86.64263199551466,
            86.10635958388607,
            84.68547834443665,
            84.42178888294046,
            82.99350463128333,
            81.88832483079982,
            80.48454451508022,
            80.50454766352,
            79.22583357780921,
            78.22606915125282,
            77.34136437767533,
        ],
        [
            86.1047679734369,
            84.80822601682708,
            83.75992763189097,
            82.7599400061917,
            82.41102170240012,
            80.56188563964137,
            79.82108914646876,
            78.90362682421414,
            78.06738570760473,
            77.17260481655234,
            75.62527089727134,
            74.48099596461824,
        ],
        [
            83.9986757302134,
            83.36406914758582,
            82.22711741778896,
            81.06469523511,
            79.90485330679479,
            79.08797010874007,
            77.92699947427735,
            77.24516197414778,
            75.76166579833394,
            75.04027198412591,
            73.96676595916652,
            73.16300781685905,
        ],
        [
            82.06739155709481,
            81.76501039089237,
            80.44959642744064,
            79.44902114965555,
            77.38814884872161,
            76.89790501258929,
            75.81741681522612,
            75.15981647996671,
            73.3162920532834,
            73.35234960370276,
            72.3200949932686,
            70.60937874252626,
        ],
        [
            79.70643544141357,
            78.75964839676564,
            78.01298877008495,
            77.19229131940683,
            76.6143658166072,
            74.9407663710337,
            74.23025076767108,
            73.04662534301784,
            72.52797788517248,
            71.22264735836347,
            70.41056513526235,
            68.67669744306497,
        ],
        [
            77.94232778654221,
            76.75586827344739,
            76.45148422120249,
            75.19729197114533,
            73.90845667226675,
            72.86425963387887,
            72.14539946346201,
            70.78955134094613,
            69.72082333713635,
            69.14438234768146,
            68.73893960963157,
            66.92615993378055,
        ],
    ]
)
CHAIN_POINTER = np.array(
    [
        [8, 4, 8, 8, 4, 8, 4, 4, 8, 4, 4, 8],
        [8, 8, 4, 4, 8, 4, 8, 8, 4, 4, 8, 8],
        [8, 4, 4, 8, 4, 4, 4, 8, 4, 8, 4, 8],
        [4, 4, 4, 8, 4, 4, 4, 8, 4, 8, 4, 8],
        [8, 4, 8, 4, 8, 8, 4, 4, 8, 4, 4, 8],
        [4, 8, 4, 8, 4, 4, 4, 8, 4, 4, 4, 8],
        [4, 4, 4, 8, 4, 8, 4, 4, 8, 4, 4, 8],
        [8, 4, 4, 4, 8, 4, 8, 4, 8, 4, 4, 8],
        [8, 4, 4, 4, 8, 4, 8, 4, 8, 4, 4, 8],
        [8, 8, 8, 8, 4, 8, 4, 8, 4, 8, 4, 8],
        [4, 8, 4, 4, 8, 8, 4, 4, 8, 8, 4, 8],
        [2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 0],
    ]
)
CHAIN_FLUX = np.array(
    [
        [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.800000011920929, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.6399999856948853, 0.0, 0.0, 5.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.5119999647140503, 0.0, 0.0, 4.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.0, 0.4095999598503113, 0.0, 3.200000047683716, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.0, 0.0, 0.32767996191978455, 0.0, 2.1599998474121094, 2.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [
            0.0,
            0.0,
            0.0,
            0.26214396953582764,
            0.0,
            1.7279999256134033,
            1.600000023841858,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
        ],
        [
            0.0,
            0.0,
            0.0,
            0.20971517264842987,
            0.0,
            1.3823999166488647,
            0.0,
            1.2799999713897705,
            0.0,
            0.0,
            0.0,
            0.0,
        ],
        [
            0.0,
            0.0,
            0.0,
            0.0,
            0.16777214407920837,
            0.0,
            1.1059199571609497,
            0.0,
            1.0239999294281006,
            0.0,
            0.0,
            0.0,
        ],
        [
            0.0,
            0.0,
            0.0,
            0.0,
            0.13421770930290222,
            0.0,
            0.8847359418869019,
            0.0,
            0.8191999197006226,
            0.0,
            0.0,
            0.0,
        ],
        [
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.1073741689324379,
            0.0,
            0.7077887654304504,
            0.0,
            0.6553599238395691,
            0.0,
            0.0,
        ],
        [
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.08589933812618256,
            0.06871946901082993,
            0.05497557669878006,
            0.6102114915847778,
            1.0124571323394775,
            0.8099657297134399,
            0.647972583770752,
        ],
    ]
)
CHAIN_TRACE = np.array(
    [
        [-32768, -32768, 1, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, 1, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, 2, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768],
        [1, -32768, -32768, 2, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, 1, -32768, 2, -32768, -32768, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, 1, -32768, 2, -32768, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, 1, -32768, 2, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, 1, -32768, 2, -32768, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, -32768, 1, -32768, 2, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, -32768, 1, -32768, 2, -32768, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, -32768, -32768, 1, -32768, 2, -32768, -32768, -32768, -32768],
        [-32768, -32768, -32768, -32768, -32768, 1, 1, 1, 3, 3, 3, 3],
    ]
)


def small(values: np.ndarray, nodata: float | None = -9999.0) -> Raster:
    return Raster(values, SMALL_TRANSFORM, "EPSG:3857", nodata)


def chain(values: np.ndarray, nodata: float | None = -9999.0) -> Raster:
    return Raster(values, CHAIN_TRANSFORM, "EPSG:3857", nodata)


def small_pointer(tmp_path: Path) -> Raster:
    return ENGINE.d8_pointer(ENGINE.condition(small(SMALL_DEM), "fill", tmp_path), tmp_path)


def centre(row: int, col: int) -> tuple[float, float]:
    return 1000.0 + 25.0 * (col + 0.5), 2000.0 - 25.0 * (row + 0.5)


def test_the_engine_is_registered_under_its_v2_name() -> None:
    assert list(TERRAIN_ENGINES) == ["numpy_d8"]
    assert TERRAIN_ENGINES["numpy_d8"] is ENGINE


def test_fill_matches_the_v2_on_a_plateau_pit_and_a_hole(tmp_path: Path) -> None:
    filled = ENGINE.condition(small(SMALL_DEM), "fill", tmp_path)
    assert filled.values.dtype == np.float64
    np.testing.assert_array_equal(filled.values, SMALL_FILL)
    assert np.isnan(filled.values[6, 2])


def test_pointer_matches_the_v2_and_codes_a_hole_as_nodata(tmp_path: Path) -> None:
    pointer = small_pointer(tmp_path)
    assert pointer.values.dtype == np.int16
    np.testing.assert_array_equal(pointer.values, SMALL_POINTER)
    assert pointer.values[6, 2] == NODATA


def test_pointer_equals_whitebox_on_a_noisy_ramp(tmp_path: Path) -> None:
    pointer = ENGINE.d8_pointer(chain(CHAIN_DEM), tmp_path)
    np.testing.assert_array_equal(pointer.values, CHAIN_POINTER)


@pytest.mark.parametrize(
    ("units", "log", "expected"),
    [
        ("cells", False, SMALL_COUNTS.astype(np.float32)),
        ("catchment area", False, (SMALL_COUNTS * 625.0).astype(np.float32)),
        ("cells", True, SMALL_LN.astype(np.float32)),
    ],
)
def test_accumulation_matches_the_v2(units: str, log: bool, expected, tmp_path: Path) -> None:
    result = ENGINE.accumulation(small_pointer(tmp_path), tmp_path, units=units, log=log)
    expected = np.where(SMALL_POINTER == NODATA, np.float32(NODATA), expected)
    assert result.values.dtype == np.float32
    np.testing.assert_array_equal(result.values, expected)


def test_streams_are_the_cells_above_the_threshold(tmp_path: Path) -> None:
    counts = ENGINE.accumulation(small_pointer(tmp_path), tmp_path, log=False)
    marks = ENGINE.streams(counts, 3.0, tmp_path)
    assert marks.values.dtype == np.int16
    # The v2 wrote -32768 off the streams, the port of the library writes 0 on data cells.
    expected = np.where(SMALL_STREAMS == 1, 1, np.where(SMALL_POINTER == NODATA, NODATA, 0))
    np.testing.assert_array_equal(marks.values, expected)


@pytest.mark.parametrize(("outlet", "distance", "snapped", "size", "cells"), SMALL_SNAPS)
def test_window_snap_and_catchment_match_the_v2(
    outlet, distance, snapped, size, cells, tmp_path: Path
) -> None:
    pointer = small_pointer(tmp_path)
    ln = ENGINE.accumulation(pointer, tmp_path)
    found, mask = ENGINE.delineate(pointer, ln, outlet, distance, tmp_path)
    assert found == pytest.approx(snapped)
    assert mask.dtype == bool
    assert np.flatnonzero(mask.ravel()).tolist() == cells
    assert mask.sum() == size


@pytest.mark.parametrize(("outlet", "distance", "snapped", "cells"), SMALL_JENSON)
def test_jenson_snap_matches_the_v2(outlet, distance, snapped, cells, tmp_path: Path) -> None:
    pointer = small_pointer(tmp_path)
    counts = ENGINE.accumulation(pointer, tmp_path, log=False)
    marks = ENGINE.streams(counts, 3.0, tmp_path)
    found, mask = ENGINE.delineate(pointer, counts, outlet, distance, tmp_path, streams=marks)
    assert found == pytest.approx(snapped)
    assert np.flatnonzero(mask.ravel()).tolist() == cells


# The efficiency of one row of a 3 x 10 ramp that falls to the east, as Whitebox read it.
RAMP = np.tile(100.0 - np.arange(10.0), (3, 1))
ONE = [1.0] + [0.0] * 9
HALVES = [2.0**-k for k in range(10)]
TWO_AT_2 = [0.0, 0.0, 2.0] + [0.0] * 7


@pytest.mark.parametrize(
    ("loading", "efficiency", "absorption", "expected"),
    [
        (ONE, 0.5, 0.0, HALVES),
        (ONE, 1.0, 0.0, [1.0] * 10),
        (ONE, 50.0, 0.0, HALVES),  # a largest value above 1 reads as percentages
        (TWO_AT_2, 0.5, [0, 0, 0, 0.5] + [0] * 6, [0, 0, 2, 1] + [0.25 / 2**k for k in range(6)]),
        (TWO_AT_2, 0.5, [0, 0, 3] + [0] * 7, [0, 0, 2] + [-0.5 / 2**k for k in range(7)]),
        (TWO_AT_2, [1, 1, 1, 0.5] + [1] * 6, 0.0, [0, 0, 2, 2] + [1] * 6),
        (TWO_AT_2, 0.0, 0.0, [0, 0, 2] + [0] * 7),
        ([0, 0, -2] + [0] * 7, 1.0, 0.0, [0, 0] + [-2] * 8),
        ([0] * 10, 1.0, [1] + [0] * 9, [0] + [-1] * 9),
        ([2] + [0] * 9, 1.0, [0] * 9 + [0.5], [2] * 10),
    ],
)
def test_mass_flux_follows_the_whitebox_semantics(
    loading, efficiency, absorption, expected, tmp_path: Path
) -> None:
    load, eff, absorb = np.zeros((3, 10)), np.ones((3, 10)), np.zeros((3, 10))
    load[1], eff[1], absorb[1] = loading, efficiency, absorption
    flux = ENGINE.mass_flux(chain(RAMP), chain(load), chain(eff), chain(absorb), tmp_path)
    assert flux.values.dtype == np.float32
    np.testing.assert_array_equal(flux.values[1], np.array(expected, dtype=np.float32))


def test_mass_flux_skips_a_hole_and_keeps_its_nodata(tmp_path: Path) -> None:
    ramp = RAMP.copy()
    ramp[1, 5] = np.nan
    load = np.zeros((3, 10))
    load[1, 0] = 1.0
    ones, zeros = np.ones((3, 10)), np.zeros((3, 10))
    flux = ENGINE.mass_flux(chain(ramp), chain(load), chain(ones), chain(zeros), tmp_path)
    assert flux.values[1].tolist() == [1, 1, 1, 1, 1, -9999, 0, 0, 0, 0]
    assert flux.nodata == -9999.0


def test_mass_flux_equals_whitebox_on_a_noisy_ramp(tmp_path: Path) -> None:
    load, eff, absorb = np.zeros((12, 12)), np.full((12, 12), 0.8), np.zeros((12, 12))
    load[2, 3], load[5, 5], load[0, 0], absorb[4, 4] = 5.0, 2.0, 1.0, 0.5
    flux = ENGINE.mass_flux(chain(CHAIN_DEM), chain(load), chain(eff), chain(absorb), tmp_path)
    np.testing.assert_array_equal(flux.values, CHAIN_FLUX.astype(np.float32))


def test_trace_counts_the_seed_paths_like_whitebox(tmp_path: Path) -> None:
    pointer = Raster(CHAIN_POINTER.astype(np.int16), CHAIN_TRANSFORM, "EPSG:3857", float(NODATA))
    seeds = np.zeros((12, 12))
    for row, col in [(0, 2), (3, 0), (2, 3)]:
        seeds[row, col] = 1.0
    seeds[2, 3] = 7.0  # the seed value does not weigh the path
    seeds[5, 5] = -1.0  # not a seed
    traced = ENGINE.trace_downstream(pointer, chain(seeds), tmp_path)
    assert traced.values.dtype == np.int32
    np.testing.assert_array_equal(traced.values, CHAIN_TRACE)


def test_trace_stops_at_a_hole_and_ignores_a_seed_on_it(tmp_path: Path) -> None:
    codes = np.full((1, 5), 2, dtype=np.int16)
    codes[0, 3] = NODATA
    pointer = Raster(codes, CHAIN_TRANSFORM, "EPSG:3857", float(NODATA))
    seeds = np.zeros((1, 5))
    seeds[0, 1] = seeds[0, 3] = 1.0
    traced = ENGINE.trace_downstream(pointer, chain(seeds), tmp_path)
    assert traced.values[0].tolist() == [NODATA, 1, 1, NODATA, NODATA]


@pytest.mark.skipif(not (ORACLE.is_file() and DEM_FILE.is_file()), reason="oracle files missing")
def test_the_v2_oracle_example_00_numpy_d8_is_reproduced_bit_for_bit(tmp_path: Path) -> None:
    import rasterio

    with rasterio.open(DEM_FILE) as src:
        values, nodata, transform = src.read(1).astype(np.float64), src.nodata, tuple(src.transform)
    values[values == nodata] = np.nan
    dem = Raster(values, transform[:6], "EPSG:2154", nodata)
    oracle = np.load(ORACLE)
    filled = ENGINE.condition(dem, "fill", tmp_path)
    stored = np.where(np.isfinite(filled.values), filled.values, nodata).astype(np.float32)
    pointer = ENGINE.d8_pointer(filled, tmp_path)
    acc = ENGINE.accumulation(pointer, tmp_path)
    assert np.array_equal(stored, oracle["terrain|dem_fill|values"])
    assert np.array_equal(pointer.values, oracle["terrain|dem_direc|values"])
    assert np.array_equal(acc.values, oracle["terrain|dem_acc|values"])
    assert pointer.values.dtype == oracle["terrain|dem_direc|values"].dtype
    assert acc.values.dtype == oracle["terrain|dem_acc|values"].dtype


def cycle_pointer() -> Raster:
    codes = np.array([[2, 32, 0]], dtype=np.int16)  # the first two cells drain to each other
    return Raster(codes, CHAIN_TRANSFORM, "EPSG:3857", float(NODATA))


@pytest.mark.parametrize(
    ("call", "code", "message"),
    [
        (
            lambda p: ENGINE.condition(small(SMALL_DEM), "breach", p),
            "E1001",
            "numpy_d8 conditions with fill; 'breach' is not implemented",
        ),
        (
            lambda p: ENGINE.condition(small(SMALL_DEM), "capped_breach", p, 2.0, 100.0),
            "E1001",
            "numpy_d8 conditions with fill; capped breach is not implemented",
        ),
        (
            lambda p: ENGINE.accumulation(cycle_pointer(), p, units="m2"),
            "E1001",
            "accumulates in 'cells' or 'catchment area'",
        ),
        (
            lambda p: ENGINE.accumulation(cycle_pointer(), p),
            "E1002",
            "the flow pointer holds a cycle, 2 cells never drain",
        ),
        (
            lambda p: ENGINE.streams(small(SMALL_COUNTS.astype(np.float32)), 0.0, p),
            "E1003",
            "a stream threshold is 0.0",
        ),
        (
            lambda p: ENGINE.delineate(
                small_pointer(p), small(SMALL_LN.astype(np.float32)), (1100.0, 1900.0), 0.0, p
            ),
            "E1003",
            "a snap distance is 0.0 m",
        ),
        (
            lambda p: ENGINE.delineate(
                small_pointer(p), small(SMALL_LN.astype(np.float32)), (5000.0, 5000.0), 50.0, p
            ),
            "E1002",
            "found no data cell in a window of 50.0 m",
        ),
        (
            lambda p: ENGINE.delineate(
                small_pointer(p),
                small(SMALL_COUNTS.astype(np.float32)),
                centre(0, 1),
                75.0,
                p,
                streams=small(np.zeros((8, 9), dtype=np.int16)),
            ),
            "E1002",
            "found no cell of the stream network in a window of 75.0 m",
        ),
    ],
)
def test_a_request_the_engine_cannot_serve_is_refused(call, code, message, tmp_path: Path) -> None:
    with pytest.raises(TerrainError) as refusal:
        call(tmp_path)
    assert refusal.value.code == code
    assert message in str(refusal.value)
