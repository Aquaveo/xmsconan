"""Tests for package_tools.packager and the matrix and profiles modules it delegates to."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

from xmsconan.build_toml import MatrixTable
from xmsconan.constants import (
    build_folder_for_generator,
    DEFAULT_REMOTE_NAME,
    GENERATOR_FOLDER_SUFFIXES,
    MSVC_VS2019_VERSION,
    MSVC_VS2026_VERSION,
    VS2019_PLATFORM_KEY,
    VS2019_REMOTE_NAME,
    VS2026_PLATFORM_KEY,
)
from xmsconan.job_tools.common import SKIP_CXX_TESTS_VARIABLE
from xmsconan.package_tools import matrix as build_matrix, packager as packager_module, profiles
from xmsconan.package_tools.matrix import (
    config_label,
    configurations,
    emitted_buildenv_keys,
    get_current_arch,
    only_msvc_version,
    summarize_filter_matches,
    validate_filter_dict,
)
from xmsconan.package_tools.packager import XmsConanPackager
from xmsconan.package_tools.profiles import PUBLIC_BUILDENV_KEYS
from .utils import patch_env

# --- the matrix's names, re-exported ---


@pytest.mark.parametrize("name", [
    "config_label",
    "configurations",
    "COVERAGE_PYBIND_BUILD_TYPE",
    "COVERAGE_TESTING_BUILD_TYPES",
    "emitted_buildenv_keys",
    "filter_matches",
    "FILTER_NESTED_KEYS",
    "FILTER_OPTION_KEYS",
    "FILTER_OPTION_VALUES",
    "FILTER_SETTING_KEYS",
    "FILTER_SETTING_VALUES",
    "get_current_arch",
    "is_instrumented_configuration",
    "only_msvc_version",
    "PYTHON_VERSION_RE",
    "summarize_filter_matches",
    "validate_filter_dict",
])
def test_packager_reexports_the_matrix(name):
    """A name that moved to the matrix module still resolves from packager, as the same object.

    The ``build.py`` template reads ``packager.configurations``, so every
    generated ``build.py`` depends on it; the rest moved with it and stay
    reachable for callers outside this repository.
    """
    assert getattr(packager_module, name) is getattr(build_matrix, name)


@pytest.mark.parametrize("name", ["DEFAULT_PYBIND_BUILD_TYPES", "DEFAULT_PYTHON_VERSIONS"])
def test_packager_class_keeps_the_matrix_defaults(name):
    """The class's public defaults still resolve on the class, as the matrix module's own objects."""
    assert getattr(XmsConanPackager, name) is getattr(build_matrix, name)


@pytest.mark.parametrize("table,expected", [
    (None, {"wheel_only": False, "compiler_runtime": None, "pybind_build_types": ("Release",)}),
    ({}, {"wheel_only": False, "compiler_runtime": None, "pybind_build_types": ("Release",)}),
    ({"compiler_runtime": ["dynamic"], "pybind_build_types": ["Release", "Debug"], "wheel_only": True},
     {"wheel_only": True, "compiler_runtime": ("dynamic",), "pybind_build_types": ("Release", "Debug")}),
    (MatrixTable(compiler_runtime=("static",)),
     {"wheel_only": False, "compiler_runtime": ("static",), "pybind_build_types": ("Release",)}),
], ids=["absent", "empty", "full", "already-a-table"])
def test_packager_resolve_matrix_keeps_the_resolved_dict_shape(table, expected):
    """The classmethod still answers as it did before the table became a MatrixTable.

    Kept for callers outside this repository: every key present, the Release
    default filled in, and the table accepted in any of the forms a caller
    might hold.
    """
    assert XmsConanPackager.resolve_matrix(table) == expected


@pytest.mark.parametrize("table,expected", [
    ({"compiler_runtimes": ["dynamic"]}, "compiler_runtimes"),
    ({"compiler_runtime": []}, "would build nothing"),
    ({"pybind_build_types": []}, "would build nothing"),
], ids=["misspelled-key", "empty-runtime-list", "empty-build-type-list"])
def test_packager_resolve_matrix_still_rejects_what_it_rejected(table, expected):
    """The shape checks come from the reader and the empty-list refusal from the fan-out; both still fire here."""
    with pytest.raises(ValueError, match=expected):
        XmsConanPackager.resolve_matrix(table)


# --- the profiles module's names, re-exported ---


@pytest.mark.parametrize("name", ["DEFAULT_PROFILE_CONF", "ProfilePlan", "PUBLIC_BUILDENV_KEYS"])
def test_packager_reexports_the_profiles_module(name):
    """A name that moved to the profiles module still resolves from packager, as the same object."""
    assert getattr(packager_module, name) is getattr(profiles, name)


_WINDOWS_PYTHON_DEBUG = {
    "os": "Windows", "build_type": "Debug", "compiler.runtime": "static",
    "options": {"pybind": True, "testing": False, "python_version": "3.13"},
}


@pytest.mark.parametrize("name,args,kwargs", [
    pytest.param("platform_key", (_WINDOWS_PYTHON_DEBUG,), {}, id="platform_key"),
    pytest.param("configuration_kind", (_WINDOWS_PYTHON_DEBUG,), {}, id="configuration_kind"),
    pytest.param("variant_applies", ({"name": "vs", "kinds": ["python"]}, _WINDOWS_PYTHON_DEBUG), {},
                 id="variant_applies"),
    pytest.param("variant_applies", ({"name": "vs", "platforms": ["linux"]}, _WINDOWS_PYTHON_DEBUG), {},
                 id="variant_does_not_apply"),
    pytest.param("profile_name", (_WINDOWS_PYTHON_DEBUG,), {}, id="profile_name"),
    pytest.param("preset_name", (_WINDOWS_PYTHON_DEBUG, "vs"), {"include_build_type": True}, id="preset_name"),
])
def test_packager_class_queries_delegate_to_the_profiles_module(name, args, kwargs):
    """Each class-level profile query answers as the module function it delegates to."""
    assert getattr(XmsConanPackager, name)(*args, **kwargs) == getattr(profiles, name)(*args, **kwargs)


# --- get_current_arch ---


@pytest.mark.parametrize("machine,expected", [
    ("x86_64", "x86_64"),
    ("AMD64", "x86_64"),
    ("arm64", "armv8"),
    ("aarch64", "armv8"),
    ("riscv64", "riscv64"),
])
def test_get_current_arch(machine, expected):
    """Platform machine string maps to Conan architecture."""
    with patch("xmsconan.package_tools.matrix.platform.machine", return_value=machine):
        assert get_current_arch() == expected


# --- XmsConanPackager init / properties ---


def test_init_sets_library_name():
    """library_name property returns init value."""
    p = XmsConanPackager("xmscore")
    assert p.library_name == "xmscore"


def test_configurations_none_before_generate():
    """Verify configurations is None before generate_configurations is called."""
    p = XmsConanPackager("xmscore")
    assert p.configurations is None


# --- generate_configurations ---


@patch_env(clear=True)
def test_generate_configurations_linux():
    """Linux config has expected shape."""
    p = XmsConanPackager("xmscore")
    configs = p.generate_configurations(system_platform="linux")
    assert len(configs) > 0
    base = configs[0]
    assert base["os"] == "Linux"
    assert base["compiler"] == "gcc"
    assert "options" in base
    assert "buildenv" in base


@patch_env(clear=True)
@pytest.mark.parametrize("platform_key,expected_msvc_version", [
    ("windows", "194"),   # CI / VS2022
    ("windows_vs2019", "192"),  # manually built, published to aquaveo-vs2019
])
def test_generate_configurations_windows_matrix(platform_key, expected_msvc_version):
    """Both msvc matrices produce the same 14-config shape, differing only in compiler.version.

    Composition with two python versions:
      4 base    (Release/Debug x dynamic/static runtime)
    + 4 wchar_t=typedef variants (one per base; all msvc)
    + 2 pybind  (Release + dynamic runtime only, one per python version)
    + 4 testing variants (one per base)
    = 14

    The pybind count is the interesting one for VS2019: nothing in the fan-out
    keys off the msvc version, so msvc 192 produces exactly the same shape as
    msvc 194.
    """
    p = XmsConanPackager("xmscore", python_versions=["3.10", "3.13"])
    configs = p.generate_configurations(system_platform=platform_key)

    assert {c["os"] for c in configs} == {"Windows"}
    assert {c["compiler"] for c in configs} == {"msvc"}
    assert {c["compiler.version"] for c in configs} == {expected_msvc_version}

    def select(**opts):
        return [c for c in configs if all(c["options"].get(k) == v for k, v in opts.items())]

    base = select(wchar_t="builtin", pybind=False, testing=False)
    typedef = select(wchar_t="typedef")
    pybind = select(pybind=True)
    testing = select(testing=True)

    assert len(base) == 4
    assert {(c["build_type"], c["compiler.runtime"]) for c in base} == {
        ("Release", "dynamic"), ("Release", "static"),
        ("Debug", "dynamic"), ("Debug", "static"),
    }
    assert len(typedef) == 4
    assert len(testing) == 4
    assert len(pybind) == 2
    assert {c["build_type"] for c in pybind} == {"Release"}
    assert {c["compiler.runtime"] for c in pybind} == {"dynamic"}
    assert {c["options"]["python_version"] for c in pybind} == {"3.10", "3.13"}
    assert len(configs) == 14


@patch_env(clear=True)
def test_matrix_compiler_runtime_drops_the_static_crt_configurations():
    """A library that ships no static-CRT build can stop producing them.

    Nothing has ever consumed a static-CRT build of some libraries, and two of
    the configurations cannot even link -- xmdf's "static" payload carries
    __declspec(dllimport) CRT references, so a /MT link of the test runner has
    unresolvable symbols. Cutting the base configurations cuts their wchar_t
    and testing copies with them.
    """
    p = XmsConanPackager("xmscore", python_versions=["3.13"],
                         matrix={"compiler_runtime": ["dynamic"]})
    configs = p.generate_configurations(system_platform="windows")

    assert {c["compiler.runtime"] for c in configs} == {"dynamic"}
    # 2 base + 2 wchar_t + 2 testing + 1 pybind (Release only, by default).
    assert len(configs) == 7


@patch_env(clear=True)
def test_matrix_compiler_runtime_is_inert_where_the_setting_does_not_exist():
    """One build.toml serves every platform, so the key cannot fail on Linux.

    Linux and macOS declare no compiler.runtime at all; a library that restricts
    it for Windows must still build there.
    """
    p = XmsConanPackager("xmscore", matrix={"compiler_runtime": ["dynamic"]})
    configs = p.generate_configurations(system_platform="linux")

    assert configs
    assert not any("compiler.runtime" in c for c in configs)


@patch_env(clear=True)
def test_matrix_pybind_build_types_restores_debug_pybind():
    """Debug+pybind is requestable without turning coverage on.

    Consumers link a Debug .pyd (bin/_<name>_d.<abi>.pyd), but the only way to
    get one used to be XMS_COVERAGE=1 -- unreachable for a Windows-only library,
    since the generated CMakeLists makes XMS_COVERAGE a FATAL_ERROR on MSVC.
    Whether the Debug module is built and whether it is instrumented are
    unrelated concerns.
    """
    p = XmsConanPackager("xmscore", python_versions=["3.13"], coverage=False,
                         matrix={"pybind_build_types": ["Release", "Debug"]})
    configs = p.generate_configurations(system_platform="windows")

    pybind = [c for c in configs if c["options"]["pybind"]]
    assert {c["build_type"] for c in pybind} == {"Release", "Debug"}
    # Still dynamic-runtime only: that gate is compiler_runtime's job, not this one.
    assert {c["compiler.runtime"] for c in pybind} == {"dynamic"}


@patch_env(clear=True)
def test_pybind_build_types_defaults_to_release_only():
    """Omitting the key leaves the historical fan-out untouched."""
    p = XmsConanPackager("xmscore", python_versions=["3.13"], coverage=False)
    configs = p.generate_configurations(system_platform="windows")

    pybind = [c for c in configs if c["options"]["pybind"]]
    assert {c["build_type"] for c in pybind} == {"Release"}


@patch_env(clear=True)
def test_coverage_obeys_an_explicit_release_only_pybind_list():
    """Coverage does not add Debug to [matrix].pybind_build_types.

    The matrix alone decides which pybind configurations exist. Adding a Debug
    one would leave every dependency needing a Debug+pybind binary, which the
    xms libraries do not publish.
    """
    p = XmsConanPackager("xmscore", python_versions=["3.13"], coverage=True,
                         matrix={"pybind_build_types": ["Release"]})
    configs = p.generate_configurations(system_platform="windows")

    pybind = [c for c in configs if c["options"]["pybind"]]
    assert {c["build_type"] for c in pybind} == {"Release"}


@patch_env(clear=True)
@pytest.mark.parametrize("system_platform", ["linux", "windows"])
def test_matrix_wheel_only_reduces_the_matrix_to_three_builds(system_platform):
    """A library whose only deliverable is the wheel builds three configurations.

    Release+testing and Debug+testing run the C++ suite; the pybind build
    carries the wheel and runs the Python suite. Everything else in the
    historical fan-out exists for a C++ consumer linking the library, which a
    wheel_only library does not have.
    """
    # Relative to the default fan-out rather than a hard-coded 5 and 13: this
    # test owns what wheel_only removes, not how large the untouched matrix is,
    # and pinning the latter reddens it whenever an unrelated axis grows.
    default = XmsConanPackager("xmscore", python_versions=["3.13"])
    default_count = len(default.generate_configurations(system_platform=system_platform))
    assert default_count > 3

    p = XmsConanPackager("xmscore", python_versions=["3.13"],
                         matrix={"wheel_only": True})
    configs = p.generate_configurations(system_platform=system_platform)

    assert len(configs) == 3
    shapes = {
        (c["build_type"], c["options"]["pybind"], c["options"]["testing"])
        for c in configs
    }
    assert shapes == {
        ("Release", True, False),
        ("Release", False, True),
        ("Debug", False, True),
    }


@patch_env(clear=True)
def test_matrix_wheel_only_leaves_every_setting_matching_except_pybind():
    """The three builds differ in build_type and pybind, and in nothing else.

    Windows is where this can break: the base matrix fans out over both CRTs
    and both wchar_t spellings, and msvc only gets a pybind variant on the
    dynamic runtime. A testing build on the static CRT would be a fourth
    configuration whose settings no longer match the wheel's.
    """
    p = XmsConanPackager("xmscore", python_versions=["3.13"],
                         matrix={"wheel_only": True})
    configs = p.generate_configurations(system_platform="windows")

    assert {c["compiler.runtime"] for c in configs} == {"dynamic"}
    assert {c["options"]["wchar_t"] for c in configs} == {"builtin"}
    for key in ("os", "arch", "compiler", "compiler.version", "compiler.cppstd"):
        assert len({c[key] for c in configs}) == 1, key


@patch_env(clear=True)
def test_matrix_wheel_only_respects_an_explicit_compiler_runtime():
    """An explicit [matrix].compiler_runtime still wins over the implied narrowing.

    wheel_only narrows to the dynamic CRT only because that is the one msvc
    gets a pybind variant on. A library that stated the restriction itself has
    already made that call, and silently overriding it would make the two keys
    disagree about which is authoritative.
    """
    p = XmsConanPackager("xmscore", python_versions=["3.13"],
                         matrix={"wheel_only": True,
                                 "compiler_runtime": ["dynamic", "static"]})
    configs = p.generate_configurations(system_platform="windows")

    assert {c["compiler.runtime"] for c in configs} == {"dynamic", "static"}


@patch_env(clear=True)
def test_matrix_wheel_only_defaults_off():
    """Omitting the key leaves the historical fan-out untouched."""
    p = XmsConanPackager("xmscore", python_versions=["3.13"])
    configs = p.generate_configurations(system_platform="linux")

    assert any(
        not c["options"]["pybind"] and not c["options"]["testing"]
        for c in configs
    )


@patch_env(clear=True)
def test_packager_runs_the_readers_matrix_checks_naming_the_conanfile():
    """A CONAN_MATRIX dict gets the reader's [matrix] checks, and their errors name the conanfile.

    The generated build.py hands the table over as a dict literal rather than
    as the table the reader produced, so the constructor is the one place the
    reader's shape checks run outside the reader. What those checks reject is
    the reader's business and is tested with it.
    """
    with pytest.raises(ValueError, match=r"^sub/conanfile\.py CONAN_MATRIX has unknown key\(s\) compiler_runtimes"):
        XmsConanPackager("xmscore", conanfile_path="sub/conanfile.py", matrix={"compiler_runtimes": ["dynamic"]})


@pytest.mark.parametrize("key", ["compiler_runtime", "pybind_build_types"])
@pytest.mark.parametrize("system_platform", ["linux", "windows"])
@patch_env(clear=True)
def test_matrix_empty_list_is_refused_when_configurations_are_generated(key, system_platform):
    """An empty list builds nothing, which looks exactly like a build that packaged nothing.

    The reader lets it through, because an empty list is well-typed and what
    it would do is the fan-out's business. The fan-out refuses it on every
    platform -- including the ones where compiler_runtime is otherwise inert.
    """
    p = XmsConanPackager("xmscore", matrix={key: []})
    with pytest.raises(ValueError, match="would build nothing"):
        p.generate_configurations(system_platform=system_platform)


@patch_env(clear=True)
def test_generate_configurations_auto_detects_platform_and_arch():
    """system_platform=None looks the platform up from platform.system() and uses the detected arch.

    The explicit-platform path keeps the configured arch; only the
    auto-detected path substitutes the machine's real architecture.
    """
    with patch("xmsconan.package_tools.matrix.platform.system", return_value="Linux"), \
            patch("xmsconan.package_tools.matrix.platform.machine", return_value="aarch64"):
        p = XmsConanPackager("xmscore")
        configs = p.generate_configurations()

    assert configs
    assert {c["os"] for c in configs} == {"Linux"}
    assert {c["arch"] for c in configs} == {"armv8"}


@patch_env(clear=True)
def test_generate_configurations_rejects_unknown_platform():
    """An unknown platform key names itself and the valid keys instead of raising AttributeError.

    The platform name reaches this method from a CLI flag, so a bare
    ``AttributeError: 'NoneType' object has no attribute 'copy'`` (the old
    behavior of ``configurations.get(...).copy()``) is not actionable.
    """
    p = XmsConanPackager("xmscore")
    with pytest.raises(ValueError) as exc_info:
        p.generate_configurations(system_platform="windows_vs2017")

    message = str(exc_info.value)
    assert "windows_vs2017" in message
    for valid in ("windows", "windows_vs2019", "linux", "darwin"):
        assert valid in message


@patch_env(clear=True)
def test_module_generate_configurations_takes_the_table_the_reader_hands_out():
    """A caller without a packager passes the reader's MatrixTable; the packager's dict route agrees."""
    from_table = build_matrix.generate_configurations(
        "linux", matrix=MatrixTable(wheel_only=True), python_versions=["3.12"])
    from_dict = XmsConanPackager("xmscore", matrix={"wheel_only": True}, python_versions=["3.12"]) \
        .generate_configurations(system_platform="linux")

    assert from_table
    assert from_table == from_dict


@patch_env(clear=True)
def test_module_generate_configurations_treats_no_table_as_an_unset_one():
    """None stands for an absent table and means the same as a table with every key unset."""
    absent = build_matrix.generate_configurations("linux", matrix=None, python_versions=["3.12"])
    unset = build_matrix.generate_configurations("linux", matrix=MatrixTable(), python_versions=["3.12"])

    assert absent
    assert absent == unset


@patch_env(clear=True)
def test_module_generate_configurations_makes_artifacts_dir_absolute():
    """A relative ``artifacts_dir`` reaches ``[buildenv]`` absolute, as the packager's constructor makes it.

    The recipe joins ``XMS_TEST_ARTIFACTS_DIR`` as it finds it while the
    build runs in Conan's build folder, so a relative value would name a
    directory under that folder.
    """
    configs = build_matrix.generate_configurations(
        "linux", python_versions=["3.13"], artifacts_dir="artifacts")

    assert {c["buildenv"]["XMS_TEST_ARTIFACTS_DIR"] for c in configs} == {os.path.abspath("artifacts")}


@patch_env(clear=True)
def test_generate_configurations_darwin():
    """Verify macOS config sets MACOSX_DEPLOYMENT_TARGET."""
    p = XmsConanPackager("xmscore")
    configs = p.generate_configurations(system_platform="darwin")
    base = configs[0]
    assert base["os"] == "Macos"
    assert base["compiler"] == "apple-clang"
    assert base["buildenv"].get("MACOSX_DEPLOYMENT_TARGET") == "15.0"


@patch_env(clear=True)
def test_generate_configurations_darwin_arm_sets_host_platform():
    """Verify macOS ARM config sets _PYTHON_HOST_PLATFORM to avoid universal2 tag."""
    p = XmsConanPackager("xmscore")
    configs = p.generate_configurations(system_platform="darwin")
    arm_configs = [c for c in configs if c["arch"] == "armv8"]
    assert len(arm_configs) > 0
    for cfg in arm_configs:
        assert cfg["buildenv"].get("_PYTHON_HOST_PLATFORM") == "macosx-15.0-arm64"


@patch_env(clear=True)
def test_wchar_t_variants_only_for_msvc():
    """Only msvc compiler gets wchar_t=typedef variants."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    typedef_configs = [c for c in p.configurations if c["options"].get("wchar_t") == "typedef"]
    assert len(typedef_configs) == 0


@patch_env(clear=True)
def test_pybind_variants_exclude_debug():
    """No pybind variant for Debug build_type."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    pybind_configs = [c for c in p.configurations if c["options"].get("pybind") is True]
    for cfg in pybind_configs:
        assert cfg["build_type"] != "Debug"


@patch_env(clear=True)
def test_pybind_debug_not_emitted_when_coverage_flag():
    """coverage=True does not add a Debug pybind config on its own.

    xmsconan_coverage looks for the Release pybind build now, so the Debug one
    would only cost every dependency a Debug+pybind binary.
    """
    p = XmsConanPackager("xmscore", coverage=True)
    p.generate_configurations(system_platform="linux")

    debug_pybind = [
        c for c in p.configurations
        if c["build_type"] == "Debug" and c["options"].get("pybind") is True
    ]
    assert not debug_pybind, (
        "coverage=True must not add a Debug+pybind config — nothing reads its "
        "instrumentation, and requiring it breaks on dependencies that publish "
        "no Debug+pybind binary"
    )


@patch_env({"XMS_COVERAGE": "1"}, clear=True)
def test_pybind_debug_not_emitted_when_xms_coverage_env():
    """XMS_COVERAGE=1 in the env is treated as coverage=True, and adds no Debug."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    debug_pybind = [
        c for c in p.configurations
        if c["build_type"] == "Debug" and c["options"].get("pybind") is True
    ]
    assert not debug_pybind


@patch_env(clear=True)
def test_pybind_and_testing_are_never_combined_in_one_config():
    """The pybind=True+testing=True combination must never be emitted.

    The packager's three derivative loops (wchar_t, pybind, testing) are
    independent fan-outs that deliberately do not cross-multiply. The
    coverage runner (``xmsconan_coverage``) drives two separate builds —
    one ``testing=True+pybind=False`` for CxxTest C++ coverage and one
    ``testing=False+pybind=True`` for pytest-cov Python coverage — so it
    no longer needs a combined config. A combined config also broke at
    pybind ``dlopen`` time when ``testing_sources`` linkage shifted (the
    pybind ``.so`` carried unresolved CxxTest symbols into the venv).
    """
    for coverage_flag in (True, False):
        p = XmsConanPackager("xmscore", coverage=coverage_flag)
        p.generate_configurations(system_platform="linux")
        combined = []
        for c in p.configurations:
            pybind_on = c["options"].get("pybind") is True
            testing_on = c["options"].get("testing") is True
            if pybind_on and testing_on:
                combined.append(c)
        assert not combined, (
            f"pybind=True+testing=True must never be emitted "
            f"(coverage={coverage_flag}); got {len(combined)} such configs: "
            f"{[c['options'] for c in combined]!r}"
        )


@patch_env({"XMS_COVERAGE": "1"}, clear=True)
def test_explicit_coverage_false_overrides_env():
    """coverage=False wins over an XMS_COVERAGE=1 env (explicit beats implicit)."""
    p = XmsConanPackager("xmscore", coverage=False)
    p.generate_configurations(system_platform="linux")

    # Asserted on buildenv rather than on which configurations exist. Coverage
    # no longer changes the configuration list, so a check counting Debug
    # pybind configurations passes whichever way the precedence resolves.
    assert p.configurations
    for cfg in p.configurations:
        assert "XMS_COVERAGE" not in cfg["buildenv"], (
            f"coverage=False must beat XMS_COVERAGE=1 in the environment; "
            f"{cfg.get('build_type')!r} / options={cfg.get('options')} was "
            f"instrumented anyway"
        )


@patch_env(clear=True)
def test_coverage_instruments_only_the_legs_it_reads_data_from():
    """coverage=True must set the recipe's coverage option, not [buildenv].

    The option is what makes instrumentation part of the package_id — an
    instrumented and a production build must never satisfy --build=missing
    for each other. It renders as ``&:coverage=True``, so it scopes to the
    library being built and never reaches dependency recipes that do not
    declare it. The old XMS_COVERAGE [buildenv] ride-along (issue #69) is
    retired with the env fallback in the CMake template.

    Instrumentation is selective. Pybind configurations get it because the
    binding layer is C++ that only a Python test can reach, so it needs its
    own .gcda to be counted at all; a pybind configuration is Release, but
    the CMake block appends ``-O0`` after CMake's ``-O3``, so its line data
    is as usable as a Debug build's. The Debug testing leg gets it because
    that is what drives C++ coverage. The Release testing leg must not --
    it exists to exercise the configuration the shipped wheel is built
    from, and instrumenting it would leave nothing running optimized code.
    """
    p = XmsConanPackager("xmscore", coverage=True)
    p.generate_configurations(system_platform="linux")

    assert any(c["options"].get("pybind") for c in p.configurations), (
        "this test is vacuous without at least one pybind configuration"
    )
    assert any(c["options"].get("coverage") for c in p.configurations), (
        "coverage mode instrumented nothing at all"
    )
    for cfg in p.configurations:
        options = cfg["options"]
        expected = bool(options.get("pybind")) or (
            bool(options.get("testing")) and cfg["build_type"] == "Debug"
        )
        assert bool(options.get("coverage")) is expected, (
            f"instrumentation should be {expected} on "
            f"{cfg.get('build_type')!r} / options={options}"
        )
        assert "XMS_COVERAGE" not in cfg["buildenv"], (
            f"the [buildenv] ride-along is retired; leaked on "
            f"{cfg.get('build_type')!r} / options={options}"
        )


@patch_env(clear=True)
def test_coverage_false_omits_the_coverage_option():
    """coverage=False must not leak instrumentation into the build profile.

    A non-coverage run reusing the same packager invocation must not
    pull instrumentation flags into the released binary — that would
    bloat object size, defeat optimization, and (more importantly)
    cause ``--coverage`` to be linked into the production wheel. Leaving
    the option out entirely (rather than writing coverage=False) keeps the
    profiles byte-identical to what they were before the option existed.
    """
    p = XmsConanPackager("xmscore", coverage=False)
    p.generate_configurations(system_platform="linux")

    for cfg in p.configurations:
        assert "coverage" not in cfg["options"], (
            f"coverage=False must not write the option; leaked on "
            f"{cfg.get('build_type')!r} / options={cfg.get('options')}"
        )
        assert "XMS_COVERAGE" not in cfg["buildenv"], (
            f"coverage=False must not export XMS_COVERAGE; leaked on "
            f"{cfg.get('build_type')!r} / options={cfg.get('options')}"
        )


@patch_env(clear=True)
def test_testing_variants_added_for_all():
    """Every base config gets a testing variant."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    testing_configs = [c for c in p.configurations if c["options"].get("testing") is True]
    assert len(testing_configs) > 0


@patch_env(clear=True)
def test_pybind_fans_out_per_python_version():
    """Each pybind variant is duplicated per configured python version."""
    p = XmsConanPackager("xmscore", python_versions=["3.10", "3.13"])
    p.generate_configurations(system_platform="linux")

    pybind_configs = [c for c in p.configurations if c["options"].get("pybind") is True]
    assert pybind_configs, "expected at least one pybind config"

    versions_seen = {c["options"].get("python_version") for c in pybind_configs}
    assert versions_seen == {"3.10", "3.13"}

    for cfg in pybind_configs:
        # python_version option must align with the buildenv var so the
        # generated cmake/profile reads back the same value.
        assert cfg["buildenv"]["PYTHON_TARGET_VERSION"] == cfg["options"]["python_version"]


@patch_env(clear=True)
def test_non_pybind_configs_have_no_python_version_option():
    """python_version is omitted from non-pybind builds (recipe drops it from package_id)."""
    p = XmsConanPackager("xmscore", python_versions=["3.10", "3.13"])
    p.generate_configurations(system_platform="linux")

    for cfg in p.configurations:
        if cfg["options"].get("pybind") is True:
            continue
        assert "python_version" not in cfg["options"]


def test_python_versions_default_when_env_unset(monkeypatch):
    """python_versions falls back to the default list when env is unset."""
    monkeypatch.delenv("PYTHON_TARGET_VERSION", raising=False)
    p = XmsConanPackager("xmscore")
    assert p.python_versions == build_matrix.DEFAULT_PYTHON_VERSIONS


def test_python_versions_honors_env_when_arg_missing(monkeypatch):
    """A single-version env override collapses the fan-out to that version."""
    monkeypatch.setenv("PYTHON_TARGET_VERSION", "3.10")
    p = XmsConanPackager("xmscore")
    assert p.python_versions == ["3.10"]


def test_python_versions_arg_wins_over_env(monkeypatch):
    """Explicit python_versions kwarg overrides the env."""
    monkeypatch.setenv("PYTHON_TARGET_VERSION", "3.10")
    p = XmsConanPackager("xmscore", python_versions=["3.13"])
    assert p.python_versions == ["3.13"]


@patch_env(clear=True)
@pytest.mark.parametrize("bogus", ["3", "3.x", "py3.13", "", "3.10.0"])
def test_python_versions_rejects_malformed_entries(bogus):
    """Non-X.Y strings fail fast instead of silently propagating."""
    with pytest.raises(ValueError):
        XmsConanPackager("xmscore", python_versions=["3.13", bogus])


@patch_env(clear=True)
def test_python_versions_rejects_non_string_entries():
    """Numeric entries are caught even though they look version-ish."""
    with pytest.raises(ValueError):
        XmsConanPackager("xmscore", python_versions=[3.13])


@patch_env(clear=True)
def test_python_versions_rejects_non_list():
    """A bare string is a common mistake but is rejected explicitly."""
    with pytest.raises(ValueError):
        XmsConanPackager("xmscore", python_versions="3.13")


@patch_env(clear=True)
def test_python_versions_empty_list_falls_back_to_default():
    """An empty list is treated like None — fall back to env / default."""
    p = XmsConanPackager("xmscore", python_versions=[])
    assert p.python_versions == build_matrix.DEFAULT_PYTHON_VERSIONS


@patch_env({"PYTHON_TARGET_VERSION": "py313"}, clear=True)
def test_python_versions_rejects_malformed_env():
    """An obviously-broken PYTHON_TARGET_VERSION is rejected too."""
    with pytest.raises(ValueError):
        XmsConanPackager("xmscore")


@patch_env(clear=True)
def test_default_python_version_uses_max_not_list_order():
    """Non-pybind buildenv seeds PYTHON_TARGET_VERSION with the highest version regardless of list order."""
    p = XmsConanPackager("xmscore", python_versions=["3.13", "3.10"])
    p.generate_configurations(system_platform="linux")
    non_pybind = [c for c in p.configurations if not c["options"].get("pybind")]
    assert non_pybind, "expected at least one non-pybind config"
    for cfg in non_pybind:
        assert cfg["buildenv"]["PYTHON_TARGET_VERSION"] == "3.13"


# --- filter_configurations ---


@patch_env(clear=True)
def test_filter_configurations_by_build_type():
    """Filters by top-level key."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    total = len(p.configurations)

    p.filter_configurations({"build_type": "Release"})
    assert all(c["build_type"] == "Release" for c in p.configurations)
    assert len(p.configurations) < total


@patch_env(clear=True)
def test_filter_configurations_by_option():
    """Filters by nested option value."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    p.filter_configurations({"options": {"testing": True}})
    assert all(c["options"]["testing"] is True for c in p.configurations)


def test_filter_configurations_noop_when_none():
    """No crash when configurations haven't been generated yet."""
    p = XmsConanPackager("xmscore")
    p.filter_configurations({"build_type": "Release"})  # Should not raise
    assert p.configurations is None


@patch_env(clear=True)
def test_filter_configurations_rejects_flat_option_key():
    """Flat pybind/testing at the top level raises instead of silently dropping.

    The old code silently ignored unknown top-level keys, which is how
    xmsconan_coverage's flat filter (issue #62) widened the build to every
    Debug configuration without anyone noticing.
    """
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    with pytest.raises(ValueError, match="pybind"):
        p.filter_configurations({"build_type": "Debug", "pybind": True})


@patch_env(clear=True)
def test_filter_configurations_drops_configs_lacking_the_option():
    """A configuration without the filtered option key does not match it.

    python_version is set only on pybind variants, so treating an absent key
    as a match kept every non-pybind configuration as well -- the coverage
    run's one-ABI Python filter selected the whole Debug matrix.
    """
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    assert any("python_version" not in c["options"] for c in p.configurations)

    p.filter_configurations({"options": {"python_version": "3.13"}})

    assert p.configurations
    assert all(c["options"].get("python_version") == "3.13" for c in p.configurations)


@patch_env(clear=True)
def test_filter_configurations_ignores_setting_absent_from_platform():
    """A Windows-only setting doesn't wipe out the Linux matrix.

    ``compiler.runtime`` exists only in the Windows configuration block. A
    build.toml ``[filter]`` that pins it has to stay usable on Linux and macOS,
    where no configuration carries the key at all.
    """
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    total = len(p.configurations)

    p.filter_configurations({"compiler.runtime": "dynamic"})
    assert len(p.configurations) == total


@patch_env(clear=True)
def test_filter_configurations_applies_platform_setting_where_present():
    """The same platform-specific key still filters on the platform that has it."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="windows")
    total = len(p.configurations)

    p.filter_configurations({"compiler.runtime": "dynamic"})
    assert p.configurations
    assert len(p.configurations) < total
    assert all(c["compiler.runtime"] == "dynamic" for c in p.configurations)


def test_filter_configurations_validates_before_generate():
    """A bad filter raises even when configurations haven't been generated yet."""
    p = XmsConanPackager("xmscore")
    with pytest.raises(ValueError, match="pybind"):
        p.filter_configurations({"pybind": True})


# --- validate_filter_dict ---


def test_validate_filter_dict_accepts_settings_and_nested_tables():
    """The documented filter shape validates clean."""
    validate_filter_dict({
        "build_type": "Debug",
        "compiler.runtime": "static",
        "options": {"pybind": True, "python_version": "3.13", "coverage": True},
        "buildenv": {"XMS_VERSION": "1.0"},
    })


def test_validate_filter_dict_rejects_non_dict():
    """A scalar where a table belongs is reported, not indexed into."""
    with pytest.raises(ValueError, match="must be a table/dict"):
        validate_filter_dict("build_type=Release")


@pytest.mark.parametrize("nested_key", ["options", "buildenv"])
def test_validate_filter_dict_rejects_scalar_nested_table(nested_key):
    """``options``/``buildenv`` must be tables of names to values."""
    with pytest.raises(ValueError, match=nested_key):
        validate_filter_dict({nested_key: True})


def test_validate_filter_dict_rejects_unknown_option():
    """A misspelled option would silently match everything, so it raises."""
    with pytest.raises(ValueError, match="pybnid"):
        validate_filter_dict({"options": {"pybnid": True}})


def test_validate_filter_dict_accepts_emitted_buildenv_names():
    """The buildenv names the profiles actually set are filterable."""
    validate_filter_dict({"buildenv": {"XMS_VERSION": "1.0", "PYTHON_TARGET_VERSION": "3.13"}})


def test_validate_filter_dict_rejects_unknown_buildenv_name():
    """A buildenv name no profile sets would match everything, so it raises."""
    with pytest.raises(ValueError, match="SOME_PROJECT_VAR"):
        validate_filter_dict({"buildenv": {"SOME_PROJECT_VAR": "1"}})


@patch_env(clear=True)
def test_emitted_buildenv_keys_covers_conditional_names():
    """The derived set includes names only some configurations carry.

    Derived from the matrix rather than hand-listed, so the macOS-only
    names come along without a second edit.
    """
    keys = emitted_buildenv_keys()
    assert {"XMS_VERSION", "PYTHON_TARGET_VERSION"} <= keys, "unconditional names"
    assert {"MACOSX_DEPLOYMENT_TARGET", "_PYTHON_HOST_PLATFORM"} <= keys
    assert "XMS_TEST_ARTIFACTS_LABEL" in keys, "added by run(), not generate_configurations"
    # Coverage mode contributes the `coverage` option now, not a buildenv
    # name — a reappearance here means the [buildenv] ride-along came back.
    assert "XMS_COVERAGE" not in keys


def test_validate_filter_dict_accepts_a_coverage_option_pin():
    """options.coverage is filterable now that coverage runs emit it."""
    validate_filter_dict({"options": {"coverage": True}})


def test_validate_filter_dict_rejects_non_bool_coverage():
    """A quoted 'true' would never equal the emitted bool, so it raises."""
    with pytest.raises(ValueError, match="coverage"):
        validate_filter_dict({"options": {"coverage": "true"}})


def test_validate_filter_dict_rejects_coverage_false():
    """coverage=false can never match, so it raises rather than selecting nothing.

    Coverage runs emit True and normal runs omit the option entirely.
    """
    with pytest.raises(ValueError, match="only be true"):
        validate_filter_dict({"options": {"coverage": False}})


@pytest.mark.parametrize("filter_dict,expected_message", [
    pytest.param({"build_type": "release"}, "must be one of", id="wrong-case-build-type"),
    pytest.param({"build_type": "Relase"}, "must be one of", id="typo-build-type"),
    pytest.param({"compiler.version": 194}, "must be one of", id="int-compiler-version"),
    pytest.param({"os": "MacOS"}, "must be one of", id="wrong-case-os"),
])
def test_validate_filter_dict_rejects_unmatchable_setting_values(filter_dict, expected_message):
    """A value no configuration carries fails at validation, not at build time.

    Rejecting a list because "a collection can never match" while accepting a
    scalar that likewise can never match was the inconsistency here.
    """
    with pytest.raises(ValueError, match=expected_message):
        validate_filter_dict(filter_dict)


@pytest.mark.parametrize("options,expected_message", [
    pytest.param({"python_version": 3.13}, "float", id="unquoted-version-is-a-float"),
    pytest.param({"python_version": "3"}, "X.Y", id="malformed-version"),
    pytest.param({"pybind": "false"}, "true or false", id="quoted-bool"),
    pytest.param({"testing": 1}, "true or false", id="int-bool"),
    pytest.param({"wchar_t": "typdef"}, "must be one of", id="typo-wchar_t"),
    pytest.param({"pybind": [True]}, "single value", id="collection-in-options"),
])
def test_validate_filter_dict_rejects_bad_option_values(options, expected_message):
    """Option values are checked, not just option names.

    ``python_version = 3.13`` is the sharp case: TOML reads it as a float, it
    matches no configuration's string value, and because non-pybind
    configurations don't carry the key at all the matrix stays non-empty — so
    the build exits 0 having quietly produced no wheel.
    """
    with pytest.raises(ValueError, match=expected_message):
        validate_filter_dict({"options": options})


def test_validate_filter_dict_accepts_valid_option_values():
    """The values the matrix does emit pass, including the enumerated ones."""
    validate_filter_dict({"options": {
        "wchar_t": "typedef", "pybind": True, "testing": False, "python_version": "3.13",
    }})


def test_validate_filter_dict_rejects_unrenderable_value():
    """Values that can't be rendered into the generated build.py are refused.

    ``build.py`` imports only argparse/json/os, so a TOML date baked in as
    ``datetime.date(...)`` would raise NameError at import.
    """
    import datetime
    with pytest.raises(ValueError, match="string, bool, or int"):
        validate_filter_dict({"build_type": datetime.date(2026, 1, 1)})


# --- summarize_filter_matches ---


@patch_env({"PYTHON_TARGET_VERSION": "3.10"}, clear=True)
def test_summarize_filter_matches_ignores_the_ambient_python_version():
    """The reference matrix must not read PYTHON_TARGET_VERSION from the shell.

    resolve_python_versions falls back to that variable, so passing None
    through made `xmsconan gen` accept or reject an options.python_version pin
    according to what the developer's shell exported, while every generated CI
    leg exports the default. Same build.toml, two answers, two machines.
    """
    summary = summarize_filter_matches({"options": {"python_version": "3.10"}})

    assert all(counts["pybind"] == 0 for counts in summary.values()), summary


@patch_env(clear=True)
def test_summarize_filter_matches_counts_survivors_per_platform():
    """Reports what a filter keeps, so a generator can catch an empty matrix."""
    summary = summarize_filter_matches({"build_type": "Release"})

    # Derived from the packager's own platform table: a new platform (windows_vs2019
    # was one) should widen this automatically rather than fail a hardcoded set.
    assert set(summary) == set(configurations)
    for platform_name, counts in summary.items():
        assert counts["total"] > 0, platform_name
        assert counts["pybind"] > 0, platform_name


@patch_env(clear=True)
def test_summarize_filter_matches_reports_zero_for_impossible_combination():
    """The testing and pybind options are never both true in one configuration."""
    summary = summarize_filter_matches({"options": {"testing": True, "pybind": True}})

    assert all(counts["total"] == 0 for counts in summary.values())


@patch_env(clear=True)
def test_summarize_filter_matches_labels_the_surviving_testing_configurations():
    """The testing labels name the directories the build will stage.

    They come from config_label, not from a second rendering of the same
    naming: the CI generator turns them into ``--label`` arguments, and a copy
    of the format would be free to drift from what run() writes into
    XMS_TEST_ARTIFACTS_LABEL.
    """
    summary = summarize_filter_matches({})

    assert summary["linux"]["testing_labels"] == ["Release-testing", "Debug-testing"]
    # msvc fans out over the runtime, and the label has to keep them apart.
    assert summary["windows"]["testing_labels"] == [
        "Release-dynamic-testing", "Release-static-testing",
        "Debug-dynamic-testing", "Debug-static-testing",
    ]


@patch_env(clear=True)
def test_summarize_filter_matches_reports_no_testing_labels_for_a_pybind_pin():
    """A build type can survive on pybind configurations that stage no runner.

    This is the gap ``total`` leaves: it counts every survivor, so a pybind-only
    filter reports configurations on a platform that will not produce a single
    ``*-testing`` directory.
    """
    summary = summarize_filter_matches({"options": {"pybind": True}})

    assert summary["linux"]["total"] > 0
    assert summary["linux"]["testing_labels"] == []


@patch_env(clear=True)
def test_summarize_filter_matches_honors_python_versions():
    """The pybind fan-out follows [ci].python_versions, not just the default.

    Without this the check would reject a legitimate ``python_version = "3.10"``
    pin in a repo whose CI builds 3.10.
    """
    default = summarize_filter_matches({"options": {"python_version": "3.10"}})
    configured = summarize_filter_matches(
        {"options": {"python_version": "3.10"}}, python_versions=["3.10", "3.13"],
    )

    assert all(counts["pybind"] == 0 for counts in default.values())
    assert all(counts["pybind"] > 0 for counts in configured.values())


def test_validate_filter_dict_rejects_collection_setting_value():
    """Filters compare by equality, so a list of build types can never match."""
    with pytest.raises(ValueError, match="single value"):
        validate_filter_dict({"build_type": ["Release", "Debug"]})


# --- create_build_profile ---


@patch_env(clear=True)
def test_create_build_profile_writes_settings_and_options(tmp_path):
    """Profile file contains [settings] and [options] sections."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    profile_path = p.create_build_profile(p.configurations[0])
    with open(profile_path, "r") as f:
        content = f.read()

    assert "[settings]" in content
    assert "[options]" in content
    assert "[buildenv]" in content
    assert "os=Linux" in content


@patch_env(clear=True)
def test_create_build_profile_not_confused_by_new_combination_keys(tmp_path):
    """
    Ensure adding a new key to combinations doesn't trip up the profile generator.

    The profile generator mixes setting names and some of its own things in the same combination dict. It has a
    hard-coded list of keys it treats as "special" and assumes everything else is a setting name (since setting names
    are an open-ended set). When new keys get added, they might be assumed to be setting names.

    It would be better to have a separate namespace for settings so this isn't an issue, but I didn't want to untangle
    that right now so I added a Band-Aid test that will catch it.
    """
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    profile_path = p.create_build_profile(p.configurations[0])
    with open(profile_path, "r") as f:
        content = f.read()

    expected = (
        '[settings]\n'
        'os=Linux\n'
        'build_type=Release\n'
        'arch=x86_64\n'
        'compiler=gcc\n'
        'compiler.version=13\n'
        'compiler.cppstd=gnu17\n'
        'compiler.libcxx=libstdc++11\n'
        '\n'
        '[options]\n'
        '&:wchar_t=builtin\n'
        '&:pybind=False\n'
        '&:testing=False\n'
        'boost/*:without_stacktrace=True\n'
        'boost/*:without_locale=True\n'
        '\n'
        '[buildenv]\n'
        'XMS_VERSION=None\n'
        'PYTHON_TARGET_VERSION=3.13\n'
        'CI_COMMIT_TAG=False\n'
        'RELEASE_PYTHON=False\n'
    )

    assert content == expected


@patch_env({"GITHUB_REF_TYPE": "tag"}, clear=True)
def test_create_build_profile_marks_a_github_tag_as_a_release():
    """RELEASE_PYTHON is True on a GitHub tag build, read from GITHUB_REF_TYPE.

    The GitHub workflow used to set it through a third-party action that
    wrote GITHUB_ENV on ``refs/tags/*``; the packager reads the host's own
    variable now, the way it has always read CI_COMMIT_TAG on GitLab.
    """
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    profile_path = p.create_build_profile(p.configurations[0])
    with open(profile_path, "r") as f:
        content = f.read()

    assert "\nCI_COMMIT_TAG=False\nRELEASE_PYTHON=True\n" in content


@patch_env(clear=True)
def test_create_build_profile_writes_profile_options(tmp_path):
    """Per-dependency option overrides result in `pkg/*:opt=value` lines being written to the profile."""
    profile_options = {
        "boost": {"wchar_t": "builtin"},
        "laslib": {"shared": True},
        "example": {"test_option": "test-value"},
    }

    p = XmsConanPackager("lidar", profile_options=profile_options)
    p.generate_configurations(system_platform="linux")

    pybind_configs = [c for c in p.configurations if c["options"].get("pybind") is True]
    assert pybind_configs, "expected at least one pybind=True configuration on Linux"
    config = pybind_configs[0]

    profile_path = p.create_build_profile(config)
    with open(profile_path, "r") as f:
        content = f.read()

    assert "os=Linux" in content
    assert "&:pybind=True" in content
    assert "boost/*:wchar_t=builtin" in content
    assert "laslib/*:shared=True" in content
    assert "example/*:test_option=test-value" in content


@patch_env(clear=True)
def test_create_build_profile_puts_wildcards_first(tmp_path):
    """Wildcard dependency options appear before non-wildcard ones."""
    profile_options = {
        "boost": {"wchar_t": "builtin"},
        "*": {"everything": True},
        "example": {"test_option": "test-value"},
    }

    p = XmsConanPackager("lidar", profile_options=profile_options)
    p.generate_configurations(system_platform="linux")

    config = p.configurations[0]
    profile_path = p.create_build_profile(config)
    with open(profile_path, "r") as f:
        content = f.read()

    boost_location = content.find('boost/*:wchar_t=builtin')
    wild_card_location = content.find('*:everything=True')
    example_location = content.find('example/*:test_option=test-value')
    assert boost_location >= 0 and wild_card_location >= 0 and example_location >= 0
    assert wild_card_location < boost_location and wild_card_location < example_location


@patch_env(clear=True)
def test_create_build_profile_with_no_profile_options(tmp_path):
    """Only the built-in boost defaults are emitted when no caller-supplied profile_options exist."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    config = p.configurations[0]

    profile_path = p.create_build_profile(config)
    with open(profile_path, "r") as f:
        content = f.read()
    # apply_boost_defaults defaults to True, so the boost defaults
    # (without_stacktrace, without_locale) are injected here.  Any other
    # `pkg/*:` line would indicate a stray caller-supplied option leaking
    # through.
    dep_lines = [line for line in content.splitlines() if "/*:" in line]
    assert dep_lines == [
        "boost/*:without_stacktrace=True",
        "boost/*:without_locale=True",
    ]


@patch_env(clear=True)
def test_create_build_profile_skips_boost_defaults_when_disabled(tmp_path):
    """apply_boost_defaults=False keeps the boost 1.86-only options out of the profile.

    The VS2019 matrix builds against the legacy Aquaveo boost/1.74.0.3, which
    may not declare without_stacktrace / without_locale; Conan fails the build
    when a profile sets an option the recipe does not define.
    """
    p = XmsConanPackager("xmscore", apply_boost_defaults=False)
    p.generate_configurations(system_platform="windows_vs2019")

    profile_path = p.create_build_profile(p.configurations[0])
    with open(profile_path, "r") as f:
        content = f.read()

    assert "boost/*:" not in content


@patch_env(clear=True)
def test_default_option_already_in_the_profile_is_kept_and_reported(capsys):
    """An option the profile already sets wins over the packager's default, and the run says so.

    Through the printer, like the rest of the packager's output: a generated
    build.py never configures logging, so a log record from here would be
    dropped. And not as a warning -- the value is the developer's, written
    on purpose.
    """
    p = XmsConanPackager("xmscore", profile_options={"boost": {"without_stacktrace": False}})
    p.generate_configurations(system_platform="windows_vs2019")

    profile_path = p.create_build_profile(p.configurations[0])
    with open(profile_path, "r") as f:
        content = f.read()

    assert "boost/*:without_stacktrace=False" in content.splitlines()
    out = capsys.readouterr().out
    assert "boost:without_stacktrace is already False in the profile options" in out
    assert "the default True was not applied" in out


@patch_env(clear=True)
def test_boost_defaults_disabled_still_honors_explicit_profile_options(tmp_path):
    """Caller-supplied boost options survive apply_boost_defaults=False."""
    p = XmsConanPackager(
        "xmscore",
        profile_options={"boost": {"shared": False}},
        apply_boost_defaults=False,
    )
    p.generate_configurations(system_platform="windows_vs2019")

    profile_path = p.create_build_profile(p.configurations[0])
    with open(profile_path, "r") as f:
        content = f.read()

    dep_lines = [line for line in content.splitlines() if "/*:" in line]
    assert dep_lines == ["boost/*:shared=False"]


# --- print_configuration_table ---


@patch_env(clear=True)
def test_print_configuration_table_all(capsys):
    """Default (None) prints all configurations."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.print_configuration_table()

    captured = capsys.readouterr()
    # Should have a row for each configuration
    assert "gcc" in captured.out


@patch_env(clear=True)
def test_print_configuration_table_subset(capsys):
    """Specific index list prints only those rows."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.print_configuration_table([0])

    captured = capsys.readouterr()
    assert "1" in captured.out  # row number 1 (0-indexed config, 1-indexed display)


@patch_env(clear=True)
def test_print_configuration_table_uses_library_name(capsys):
    """Table headers use the actual library name, not a hardcoded value."""
    p = XmsConanPackager("xmsgrid")
    p.generate_configurations(system_platform="linux")
    p.print_configuration_table()

    captured = capsys.readouterr()
    assert "xmsgrid:wchar_t" in captured.out
    assert "xmsgrid:pybind" in captured.out
    assert "xmsgrid:testing" in captured.out


# --- run ---


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_returns_zero_on_success(mock_run):
    """All configurations pass → returns 0."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    # Filter to just one config for speed
    p.filter_configurations({"build_type": "Release", "options": {"testing": False, "pybind": False}})

    result = p.run()
    assert result == 0
    assert mock_run.call_count >= 1


@patch_env(clear=True)
@patch(
    "xmsconan.package_tools.packager.subprocess.run",
    side_effect=subprocess.CalledProcessError(1, "conan"),
)
def test_run_returns_failure_count(mock_run):
    """Failed configurations → returns count of failures."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": False, "pybind": False}})

    result = p.run()
    assert result > 0


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_without_log_dir_inherits_stdout(mock_run):
    """Default run() lets conan create inherit stdout (no redirection)."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": False, "pybind": False}})

    p.run()

    assert "stdout" not in mock_run.call_args.kwargs


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_log_dir_redirects_output_per_configuration(mock_run, tmp_path, capsys):
    """log_dir writes <library>-<label>.log per config and prints a pointer."""
    log_dir = tmp_path / "logs"  # created by run(), not by the test
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": True}})

    p.run(log_dir=str(log_dir))

    expected = log_dir / "xmscore-Release-testing.log"
    assert expected.is_file()
    assert mock_run.call_args.kwargs["stdout"].name == str(expected)
    assert mock_run.call_args.kwargs["stderr"] == subprocess.STDOUT
    assert str(expected) in capsys.readouterr().out


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_log_dir_writes_one_log_per_msvc_configuration(mock_run, tmp_path):
    """The whole msvc matrix lands in distinct log files — nothing is truncated.

    compiler.runtime fans the msvc matrix out over dynamic/static but was once
    missing from the config label, so 14 configurations shared 8 log paths and
    each static build silently destroyed the dynamic build's log.
    """
    log_dir = tmp_path / "logs"
    p = XmsConanPackager("xmscore", python_versions=["3.10", "3.13"])
    p.generate_configurations(system_platform="windows_vs2019")

    p.run(log_dir=str(log_dir))

    assert len(p.configurations) == 14  # the documented VS2019 matrix
    assert len(list(log_dir.glob("*.log"))) == len(p.configurations)


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_empty_log_dir_does_not_scatter_logs_into_cwd(mock_run, tmp_path, monkeypatch):
    """An empty --log-dir behaves like None instead of writing bare filenames."""
    monkeypatch.chdir(tmp_path)
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": True}})

    p.run(log_dir="")

    assert "stdout" not in mock_run.call_args.kwargs
    assert list(tmp_path.iterdir()) == []


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_log_dir_archives_previous_runs_log(mock_run, tmp_path):
    """Re-running keeps the earlier run's log instead of truncating it."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    previous = log_dir / "xmscore-Release-testing.log"
    previous.write_text("first run: the compiler errors the developer needs")

    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": True}})

    p.run(log_dir=str(log_dir))

    archived = list(log_dir.glob("xmscore-Release-testing.*.log"))
    assert len(archived) == 1
    assert archived[0].read_text() == "first run: the compiler errors the developer needs"
    assert previous.is_file() and previous.read_text() == ""  # current run's log


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_log_dir_archive_disambiguates_same_second(mock_run, tmp_path):
    """A second archive with the same mtime second gets a counter suffix.

    Two runs of a configuration that fails immediately share an mtime second,
    so the timestamp alone is not a unique archive name.
    """
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    previous = log_dir / "xmscore-Release-testing.log"
    previous.write_text("current")
    stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(os.path.getmtime(previous)))
    already_archived = log_dir / f"xmscore-Release-testing.{stamp}.log"
    already_archived.write_text("older")

    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": True}})

    p.run(log_dir=str(log_dir))

    assert already_archived.read_text() == "older"
    assert (log_dir / f"xmscore-Release-testing.{stamp}.1.log").read_text() == "current"
    assert previous.read_text() == ""  # current run's log


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
@patch("xmsconan.package_tools.packager.os.makedirs", side_effect=OSError("read-only file system"))
def test_run_survives_unusable_log_dir(mock_makedirs, mock_run, tmp_path, capsys):
    """A log directory that can't be created warns and builds anyway.

    An OSError escaping here would skip run()'s summary table and take down a
    multi-hour matrix over a logging problem.
    """
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": True}})

    assert p.run(log_dir=str(tmp_path / "logs")) == 0

    assert "stdout" not in mock_run.call_args.kwargs
    assert "could not create log directory" in capsys.readouterr().out


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_survives_unwritable_log_file(mock_run, tmp_path, capsys):
    """A log file that can't be opened warns and builds on the console instead.

    Distinct from the unusable-log-directory case above: there ``os.makedirs``
    fails and ``run()`` drops logging for the whole matrix; here the directory
    is fine and only the per-configuration log file cannot be opened, which
    ``_conan_create`` has to absorb by itself. An OSError escaping either
    handler would take down a multi-hour matrix over a logging problem.

    ``open`` is patched (rather than the file being made unopenable on disk)
    because no cross-platform on-disk state produces this failure: an
    unwritable path is renamed out of the way by the archive step first, and
    Windows ignores the read-only bit on directories.
    """
    real_open = open

    def open_failing_for_logs(file, *args, **kwargs):
        if str(file).endswith(".log"):
            raise OSError("no space left on device")
        return real_open(file, *args, **kwargs)

    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": True}})

    with patch("builtins.open", side_effect=open_failing_for_logs):
        assert p.run(log_dir=str(tmp_path / "logs")) == 0

    assert "stdout" not in mock_run.call_args.kwargs
    out = capsys.readouterr().out
    assert "could not write" in out and "falling back to console output" in out


@patch_env(clear=True)
@pytest.mark.parametrize("build_missing,expected", [(True, True), (False, False)])
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_passes_build_missing_to_conan(mock_run, build_missing, expected):
    """build_missing=True puts --build=missing on the conan create argv."""
    p = XmsConanPackager("xmscore", build_missing=build_missing)
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": True}})

    p.run()

    assert ("--build=missing" in mock_run.call_args[0][0]) is expected


# --- upload ---


@patch_env(clear=True)
@pytest.mark.parametrize("kwargs,expected_remote", [
    ({}, DEFAULT_REMOTE_NAME),  # default keeps every existing caller on the CI remote
    ({"remote": VS2019_REMOTE_NAME}, VS2019_REMOTE_NAME),  # manual VS2019 builds
])
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_upload_calls_conan_upload(mock_run, kwargs, expected_remote):
    """upload() calls conan upload with the correct command/remote and returns 0."""
    p = XmsConanPackager("xmscore")
    assert p.upload("7.0.0", **kwargs) == 0

    mock_run.assert_called_once()
    cmd = mock_run.call_args[0][0]
    assert cmd[0] == "conan"
    assert "upload" in cmd
    assert "xmscore/7.0.0*" in cmd
    assert cmd[cmd.index("-r") + 1] == expected_remote
    # No query given: conan matches by reference only, the historical behavior.
    assert "-p" not in cmd


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_upload_restricts_binaries_with_package_query(mock_run, capsys):
    """package_query becomes `-p <query>` so only the intended binaries publish.

    Without it `conan upload` selects by reference alone: on a workstation that
    is both the VS2019 build box and a normal dev machine, every msvc 194
    binary of that version would land on the VS2019 remote and exit 0.
    """
    p = XmsConanPackager("xmscore")
    query = f"compiler.version={MSVC_VS2019_VERSION}"

    assert p.upload("7.0.0", remote=VS2019_REMOTE_NAME, package_query=query) == 0

    cmd = mock_run.call_args[0][0]
    assert cmd[cmd.index("-p") + 1] == query
    assert query in capsys.readouterr().out


@patch_env(clear=True)
@patch(
    "xmsconan.package_tools.packager.subprocess.run",
    side_effect=subprocess.CalledProcessError(3, "conan"),
)
def test_upload_returns_nonzero_on_called_process_error(mock_run, capsys):
    """A failed conan upload is reported and returns 1 instead of faking success."""
    p = XmsConanPackager("xmscore")
    # Should not raise — CalledProcessError is caught and turned into an exit code.
    assert p.upload("7.0.0", remote="aquaveo-vs2019") == 1

    out = capsys.readouterr().out
    assert "ERROR uploading xmscore/7.0.0* to aquaveo-vs2019" in out
    assert "exited 3" in out
    assert "All packages uploaded successfully" not in out


# --- artifacts_dir ---


def test_init_accepts_artifacts_dir(tmp_path):
    """artifacts_dir is stored as an absolute path."""
    p = XmsConanPackager("xmscore", artifacts_dir=str(tmp_path / "arts"))
    assert p._artifacts_dir == str(tmp_path / "arts")


def test_init_artifacts_dir_defaults_to_none():
    """artifacts_dir is None when not provided."""
    p = XmsConanPackager("xmscore")
    assert p._artifacts_dir is None


@patch_env(clear=True)
def test_generate_configurations_injects_artifacts_dir(tmp_path):
    """Every configuration gets XMS_TEST_ARTIFACTS_DIR when artifacts_dir set."""
    p = XmsConanPackager("xmscore", artifacts_dir=str(tmp_path))
    p.generate_configurations(system_platform="linux")

    for cfg in p.configurations:
        assert cfg["buildenv"]["XMS_TEST_ARTIFACTS_DIR"] == str(tmp_path)


@patch_env(clear=True)
def test_generate_configurations_no_artifacts_dir():
    """XMS_TEST_ARTIFACTS_DIR absent when artifacts_dir not set."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")

    for cfg in p.configurations:
        assert "XMS_TEST_ARTIFACTS_DIR" not in cfg["buildenv"]


# --- _config_label ---


@patch_env(clear=True)
def test_config_label_testing():
    """Testing config produces 'Release-testing' label."""
    p = XmsConanPackager("xmscore")
    combo = {"build_type": "Release", "options": {"testing": True, "pybind": False, "wchar_t": "builtin"}}
    assert p._config_label(combo) == "Release-testing"


@patch_env(clear=True)
def test_config_label_pybind():
    """Pybind config produces 'Release-pybind' label."""
    p = XmsConanPackager("xmscore")
    combo = {"build_type": "Release", "options": {"testing": False, "pybind": True, "wchar_t": "builtin"}}
    assert p._config_label(combo) == "Release-pybind"


@patch_env(clear=True)
def test_config_label_wchar_typedef():
    """wchar_t=typedef suffix appears in label."""
    p = XmsConanPackager("xmscore")
    combo = {"build_type": "Release", "options": {"testing": True, "pybind": False, "wchar_t": "typedef"}}
    assert p._config_label(combo) == "Release-testing-wchar_typedef"


@patch_env(clear=True)
def test_config_label_plain():
    """Plain config (no testing, no pybind) is just build_type."""
    p = XmsConanPackager("xmscore")
    combo = {"build_type": "Debug", "options": {"testing": False, "pybind": False, "wchar_t": "builtin"}}
    assert p._config_label(combo) == "Debug"


@patch_env(clear=True)
def test_config_label_includes_compiler_runtime():
    """Verify msvc's dynamic/static runtime is part of the label."""
    p = XmsConanPackager("xmscore")
    combo = {
        "build_type": "Release",
        "compiler.runtime": "static",
        "options": {"testing": True, "pybind": False, "wchar_t": "typedef"},
    }
    assert p._config_label(combo) == "Release-static-testing-wchar_typedef"


@patch_env(clear=True)
def test_config_labels_unique_across_msvc_matrix():
    """Every configuration of the msvc matrix gets its own label.

    The label names both the per-configuration log file and the test-artifact
    directory, so a duplicate label means one configuration's evidence
    overwrites another's.
    """
    p = XmsConanPackager("xmscore", python_versions=["3.10", "3.13"])
    p.generate_configurations(system_platform="windows_vs2019")

    labels = [p._config_label(c) for c in p.configurations]
    assert len(labels) == len(set(labels)) == 14
    assert {"Release-dynamic-testing", "Release-static-testing"} <= set(labels)


# --- run with artifacts ---


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_injects_label_into_profile(mock_run, tmp_path):
    """Profile written during run() contains XMS_TEST_ARTIFACTS_LABEL."""
    p = XmsConanPackager("xmscore", artifacts_dir=str(tmp_path))
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Release", "options": {"testing": True}})

    p.run()

    # Read the profile that was written
    profile_path = p._temp_dir_path + "/temp_profile"
    with open(profile_path, "r") as f:
        content = f.read()
    assert "XMS_TEST_ARTIFACTS_LABEL=Release-testing" in content
    assert f"XMS_TEST_ARTIFACTS_DIR={tmp_path}" in content


# --- test sharding ---


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_skips_tests_when_sharding(mock_run, tmp_path):
    """Testing configs get XMS_SKIP_CXX_TESTS=1 when test_shards > 1."""
    p = XmsConanPackager("xmscore", artifacts_dir=str(tmp_path), test_shards=4)
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Debug", "options": {"testing": True}})

    p.run()

    # Read through the constant `xmsconan job build --defer-cxx-tests` sets,
    # so a rename that left this literal behind fails here rather than in CI.
    call_kwargs = mock_run.call_args_list[0]
    env = call_kwargs.kwargs.get('env') or call_kwargs[1].get('env')
    assert env is not None
    assert env.get(SKIP_CXX_TESTS_VARIABLE) == '1'


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_no_skip_without_sharding(mock_run):
    """Testing configs run tests normally when test_shards is 0."""
    p = XmsConanPackager("xmscore")
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Debug", "options": {"testing": True}})

    p.run()

    call_kwargs = mock_run.call_args_list[0]
    env = call_kwargs.kwargs.get('env') or call_kwargs[1].get('env')
    assert env is None


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run", return_value=subprocess.CompletedProcess([], 0))
def test_run_fails_when_the_sharded_runner_is_missing(mock_run, tmp_path):
    """A missing runner fails the run instead of reporting success.

    With test_shards > 1 the recipe skips cmake.test() so these shards are the
    only thing that runs the C++ tests. Warning and returning [] therefore
    printed "All configurations built successfully" for a run in which no test
    executed at all.
    """
    artifacts_dir = tmp_path / "artifacts"
    (artifacts_dir / "Debug-testing").mkdir(parents=True)  # no runner inside

    p = XmsConanPackager("xmscore", artifacts_dir=str(artifacts_dir), test_shards=2)
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Debug", "options": {"testing": True}})

    assert p.run() != 0


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run", return_value=subprocess.CompletedProcess([], 0))
def test_run_reports_a_missing_runner_as_its_own_fault(mock_run, tmp_path, capsys):
    """A runner that was never built is not reported as a shard that failed.

    The two have different remedies -- fix the build vs. read the test output
    -- and the summary line is where an operator looks first. Folding both into
    "N test shard(s) failed" renamed the cause the ERROR above had already got
    right. The internal `-runner-missing` marker `_run_sharded_tests` uses to
    tell `run` apart must not reach that line either.
    """
    artifacts_dir = tmp_path / "artifacts"
    (artifacts_dir / "Debug-testing").mkdir(parents=True)  # no runner inside

    p = XmsConanPackager("xmscore", artifacts_dir=str(artifacts_dir), test_shards=2)
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Debug", "options": {"testing": True}})
    p.run()

    output = capsys.readouterr().out
    assert "ran no C++ test at all -- test runner missing: Debug-testing" in output
    assert "test shard(s) failed" not in output
    assert "runner-missing" not in output.replace("test runner missing", "")


@patch("xmsconan.package_tools.packager.subprocess.run")
def test_collect_dependency_libs_reports_an_unusable_conan_home(mock_run, tmp_path, capsys):
    """A failed `conan config home` says so instead of staging nothing quietly.

    Unchecked, its empty stdout made cache_pkg_dir the cwd-relative 'p', which
    almost never exists -- so the wheel repair got no dependency libraries and
    the only symptom was an import error much later, in a different tool.
    """
    mock_run.return_value = subprocess.CompletedProcess(
        [], 1, stdout="", stderr="ERROR: conan home is not configured"
    )
    output_dir = tmp_path / "libs"

    XmsConanPackager("xmsvtk").collect_dependency_libs(str(output_dir))

    output = capsys.readouterr().out
    assert "no dependency libraries will be staged" in output
    assert "conan home is not configured" in output
    assert not output_dir.exists()


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run", return_value=subprocess.CompletedProcess([], 0))
def test_run_sharded_tests_invokes_runner(mock_run, tmp_path):
    """After build, runner is invoked N times with GTEST shard env vars."""
    artifacts_dir = tmp_path / "artifacts"
    label_dir = artifacts_dir / "Debug-testing"
    label_dir.mkdir(parents=True)

    # Create a fake runner binary
    runner_name = "runner.exe" if sys.platform == "win32" else "runner"
    runner_path = label_dir / runner_name
    runner_path.write_bytes(b"\x7fELF")
    runner_path.chmod(0o755)

    p = XmsConanPackager("xmscore", artifacts_dir=str(artifacts_dir), test_shards=2)
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Debug", "options": {"testing": True}})

    result = p.run()
    assert result == 0

    # First call is conan create, remaining calls are shard runs
    runner_calls = [call for call in mock_run.call_args_list if Path(call.args[0][0]) == runner_path]
    assert len(runner_calls) == 2

    # Verify shard env vars
    shard_envs = []
    for call in runner_calls:
        env = call.kwargs.get('env') or call[1].get('env', {})
        shard_envs.append((env.get('GTEST_TOTAL_SHARDS'), env.get('GTEST_SHARD_INDEX')))
    shard_envs.sort(key=lambda x: x[1])
    assert shard_envs == [('2', '0'), ('2', '1')]


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_no_shard_when_shards_is_one(mock_run):
    """test_shards=1 does NOT trigger sharding — tests run normally."""
    p = XmsConanPackager("xmscore", test_shards=1)
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Debug", "options": {"testing": True}})

    p.run()

    call_kwargs = mock_run.call_args_list[0]
    env = call_kwargs.kwargs.get('env') or call_kwargs[1].get('env')
    assert env is None


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run", return_value=subprocess.CompletedProcess([], 0))
def test_run_sharded_tests_handles_subprocess_exception(mock_run, tmp_path):
    """Exception in a shard thread is caught and reported as a failure."""
    artifacts_dir = tmp_path / "artifacts"
    label_dir = artifacts_dir / "Debug-testing"
    label_dir.mkdir(parents=True)

    runner_name = "runner.exe" if sys.platform == "win32" else "runner"
    runner_path = label_dir / runner_name
    runner_path.write_bytes(b"\x7fELF")
    runner_path.chmod(0o755)

    # First call (conan create) succeeds; subsequent calls (shards) raise OSError
    mock_run.side_effect = [
        subprocess.CompletedProcess([], 0),
        OSError("runner crashed"),
        OSError("runner crashed"),
    ]

    p = XmsConanPackager("xmscore", artifacts_dir=str(artifacts_dir), test_shards=2)
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Debug", "options": {"testing": True}})

    result = p.run()
    assert result > 0  # failures reported, not an unhandled crash


@patch_env(clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run", return_value=subprocess.CompletedProcess([], 0))
def test_run_sharded_tests_handles_timeout(mock_run, tmp_path):
    """Verify TimeoutExpired in a shard is caught and reported as a failure."""
    artifacts_dir = tmp_path / "artifacts"
    label_dir = artifacts_dir / "Debug-testing"
    label_dir.mkdir(parents=True)

    runner_name = "runner.exe" if sys.platform == "win32" else "runner"
    runner_path = label_dir / runner_name
    runner_path.write_bytes(b"\x7fELF")
    runner_path.chmod(0o755)

    mock_run.side_effect = [
        subprocess.CompletedProcess([], 0),  # conan create
        subprocess.TimeoutExpired("runner", 600),  # shard 0 times out
        subprocess.CompletedProcess([], 0),  # shard 1 passes
    ]

    p = XmsConanPackager("xmscore", artifacts_dir=str(artifacts_dir), test_shards=2)
    p.generate_configurations(system_platform="linux")
    p.filter_configurations({"build_type": "Debug", "options": {"testing": True}})

    result = p.run()
    assert result > 0  # one shard failed


# --- collect_dependency_libs ---


# 1980-01-01 UTC; ZIP timestamps cannot go earlier.
ZIP_EPOCH = 315532800


@patch("xmsconan.package_tools.packager.subprocess.run")
def test_collect_dependency_libs_rewrites_pre_1980_mtimes(mock_run, tmp_path):
    """Verify staged libraries get a ZIP-representable mtime.

    Conan zeroes mtimes in package tarballs, so libraries restored from a
    remote are dated 1970. Copying that mtime through to the staging dir
    makes the wheel repair tools fail with "ZIP does not support
    timestamps before 1980".
    """
    conan_home = tmp_path / "conan_home"
    pkg_dir = conan_home / "p" / "somepkg" / "p" / "bin"
    pkg_dir.mkdir(parents=True)
    for name in ("msvcp140.dll", "libfoo.dylib", "libbar.so"):
        lib = pkg_dir / name
        lib.write_bytes(b"MZ")
        os.utime(lib, (0, 0))

    mock_run.return_value = subprocess.CompletedProcess(
        [], 0, stdout=f"{conan_home}\n"
    )

    output_dir = tmp_path / "libs"
    XmsConanPackager("xmsvtk").collect_dependency_libs(str(output_dir))

    staged = sorted(p.name for p in output_dir.iterdir())
    assert staged == ["libbar.so", "libfoo.dylib", "msvcp140.dll"]
    for lib in output_dir.iterdir():
        assert lib.stat().st_mtime >= ZIP_EPOCH, f"{lib.name} is not ZIP-representable"


@patch("xmsconan.package_tools.packager.subprocess.run")
def test_collect_dependency_libs_skips_non_libraries(mock_run, tmp_path):
    """Verify only shared libraries are staged."""
    conan_home = tmp_path / "conan_home"
    pkg_dir = conan_home / "p" / "somepkg" / "p" / "bin"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "libbaz.so.1.2").write_bytes(b"\x7fELF")
    (pkg_dir / "readme.txt").write_text("not a library")
    (pkg_dir / "tool.exe").write_bytes(b"MZ")

    mock_run.return_value = subprocess.CompletedProcess(
        [], 0, stdout=f"{conan_home}\n"
    )

    output_dir = tmp_path / "libs"
    XmsConanPackager("xmsvtk").collect_dependency_libs(str(output_dir))

    assert sorted(p.name for p in output_dir.iterdir()) == ["libbaz.so.1.2"]


# --- profile generation (write_profiles / profile_name) ---


def _packager_for(system_platform, **kwargs):
    """Packager with the deterministic matrix for ``system_platform`` generated.

    The two inputs that would otherwise be read from the developer's shell are
    pinned: python_versions falls back to PYTHON_TARGET_VERSION and coverage to
    XMS_COVERAGE, and either one exported locally changes the matrix these tests
    assert literal names and counts against. Pinned rather than patched over the
    environment, because callers here set other variables deliberately -- and
    the env fallbacks have their own tests.
    """
    kwargs.setdefault("python_versions", ["3.13"])
    kwargs.setdefault("coverage", False)
    packager = XmsConanPackager("xmscore", **kwargs)
    packager.generate_configurations(system_platform)
    return packager


def _linux_packager(**kwargs):
    """Packager with the deterministic linux matrix already generated."""
    return _packager_for("linux", **kwargs)


@pytest.mark.parametrize("configuration,expected", [
    pytest.param({"os": "Macos", "build_type": "Release",
                  "options": {"pybind": False, "testing": False}},
                 "mac_os_library_release", id="mac-library"),
    pytest.param({"os": "Linux", "build_type": "Debug",
                  "options": {"pybind": False, "testing": True}},
                 "linux_testing_debug", id="linux-testing-debug"),
    pytest.param({"os": "Macos", "build_type": "Release",
                  "options": {"pybind": True, "testing": False, "python_version": "3.13"}},
                 "mac_os_python_release_py313", id="mac-python-py313"),
    pytest.param({"os": "Windows", "build_type": "Debug", "compiler.runtime": "static",
                  "options": {"pybind": False, "testing": False, "wchar_t": "typedef"}},
                 "windows_library_debug_typedef_static", id="windows-wchar-runtime"),
])
def test_profile_name(configuration, expected):
    """Configuration maps to the xmsvtk-style profile file stem."""
    assert profiles.profile_name(configuration) == expected


def test_write_profiles_writes_one_file_per_configuration(tmp_path):
    """Every configuration produces its own profile, and none overwrite each other."""
    packager = _linux_packager()

    written = packager.write_profiles(str(tmp_path))

    # The linux matrix: library and testing at Debug and Release, plus one
    # pybind configuration at the default python version.
    assert len(written) == 5
    assert len(set(written)) == len(written)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(os.path.basename(w) for w in written)


def test_write_profiles_returns_sorted_paths(tmp_path):
    """Returned paths are sorted so callers get a stable order."""
    written = _linux_packager().write_profiles(str(tmp_path))

    assert written == sorted(written)


@patch_env({"AQUAPI_PASSWORD": "s3cret-value", "AQUAPI_USERNAME": "ci-bot"})
def test_write_profiles_omits_credentials(tmp_path):
    """Credentials present in the environment never reach a profile on disk."""
    written = _linux_packager().write_profiles(str(tmp_path))

    contents = "\n".join(p.read_text() for p in tmp_path.iterdir())
    assert written, "no profiles written -- the assertions below would pass vacuously"
    assert "s3cret-value" not in contents
    assert "ci-bot" not in contents
    assert "AQUAPI_PASSWORD" not in contents


def test_write_profiles_keeps_public_buildenv(tmp_path):
    """Non-credential build variables are still written."""
    _linux_packager().write_profiles(str(tmp_path))

    contents = (tmp_path / "linux_library_release.txt").read_text()
    assert "PYTHON_TARGET_VERSION=" in contents


def test_write_profiles_drops_unset_values(tmp_path):
    """An unset variable is omitted rather than serialized as the string 'None'."""
    written = _linux_packager().write_profiles(str(tmp_path))

    contents = "\n".join(p.read_text() for p in tmp_path.iterdir())
    assert written, "no profiles written -- the assertion below would pass vacuously"
    assert "=None" not in contents


def test_write_profiles_emits_default_conf(tmp_path):
    """Generated profiles pin the CMake generator so it does not vary by machine."""
    _linux_packager().write_profiles(str(tmp_path))

    contents = (tmp_path / "linux_library_release.txt").read_text()
    assert "[conf]" in contents
    assert "tools.cmake.cmaketoolchain:generator=Ninja Multi-Config" in contents


def test_write_profiles_conf_is_overridable(tmp_path):
    """A repo can replace the default [conf] entries."""
    packager = _linux_packager(profile_conf={"tools.cmake.cmaketoolchain:generator": "Xcode"})

    packager.write_profiles(str(tmp_path))

    contents = (tmp_path / "linux_library_release.txt").read_text()
    assert "tools.cmake.cmaketoolchain:generator=Xcode" in contents


def test_write_profiles_omits_conf_when_empty(tmp_path):
    """An empty profile_conf omits the section entirely."""
    packager = _linux_packager(profile_conf={})

    packager.write_profiles(str(tmp_path))

    assert "[conf]" not in (tmp_path / "linux_library_release.txt").read_text()


def test_write_profiles_includes_dependency_options(tmp_path):
    """Per-dependency options reach the profile so package ids match the build."""
    packager = _linux_packager(profile_options={"boost": {"without_locale": True}})

    packager.write_profiles(str(tmp_path))

    assert "boost/*:without_locale=True" in (tmp_path / "linux_library_release.txt").read_text()


@patch_env({"AQUAPI_PASSWORD": "s3cret-value", "AQUAPI_USERNAME": "ci-bot"})
def test_create_build_profile_omits_credentials():
    """The ephemeral build profile carries no credentials either.

    Being temporary is not protection. Conan echoes whichever profile it is
    handed to stdout under "Input profiles" before every build, so a secret
    placed here lands in the CI job log and outlives the file by however long
    the log is retained.
    """
    packager = _linux_packager()

    path = packager.create_build_profile(packager.configurations[0])

    with open(path) as profile:
        contents = profile.read()
    assert "s3cret-value" not in contents
    assert "ci-bot" not in contents
    assert "AQUAPI_PASSWORD" not in contents


@patch_env({"AQUAPI_PASSWORD": "s3cret-value", "AQUAPI_USERNAME": "ci-bot"})
def test_generate_configurations_keeps_credentials_out_of_buildenv():
    """Credentials never enter buildenv, which is what both profiles serialize.

    Guards the fix at its source rather than at either serializer: a new
    profile writer added later inherits the guarantee instead of having to
    re-implement the filtering.
    """
    configurations = _linux_packager().generate_configurations(system_platform="linux")

    assert configurations, "no configurations -- the assertion below would pass vacuously"
    for configuration in configurations:
        leaked = [key for key in configuration["buildenv"] if key.startswith("AQUAPI_")]
        assert not leaked, f"credential keys reached buildenv: {leaked}"


def test_configurations_covers_every_platform_the_allow_list_test_parametrizes():
    """Pin the platform table, because the test below parametrizes over it.

    ``sorted(configurations)`` is the parametrize axis, so a platform dropped
    from the table takes its allow-list check away with it and the suite still
    passes -- one platform lighter, and silently. Naming the set here turns
    that narrowing into a failure that says which platform went missing.
    """
    assert set(configurations) == {"windows", "windows_vs2019", "windows_vs2026", "linux", "darwin"}


@patch_env({
    "AQUAPI_PASSWORD": "s3cret-value",
    "AQUAPI_USERNAME": "ci-bot",
    "CONAN_PASSWORD_AQUAVEO": "conan-secret",
    "GITHUB_TOKEN": "gh-token",
})
@pytest.mark.parametrize("system_platform", sorted(configurations))
def test_every_generated_buildenv_key_is_public(system_platform):
    """Every [buildenv] name in every configuration is on the allow-list.

    Both profiles are public -- the committed one, and the ephemeral one that
    `create_build_profile` prints before conan echoes it under "Input
    profiles" -- so nothing can be filtered out on the way to disk; a secret
    has to be absent from buildenv altogether. This is the guard for that: a
    new [buildenv] entry fails here until it is consciously added to
    PUBLIC_BUILDENV_KEYS, which is the moment to ask whether it belongs in a
    job log. The credential-shaped variables above are set so a generator that
    copies its environment into buildenv fails here rather than passes.

    run() adds one more name to the copy it hands conan; the test below
    covers that profile, since this one never sees it.
    """
    generated = _packager_for(system_platform, coverage=True).configurations

    assert generated, "no configurations -- the assertion below would pass vacuously"
    for configuration in generated:
        outside = sorted(set(configuration["buildenv"]) - PUBLIC_BUILDENV_KEYS)
        assert not outside, (
            f"{config_label(configuration)}: buildenv keys outside PUBLIC_BUILDENV_KEYS: {outside}"
        )


def _buildenv(profile_text):
    """A serialized profile's ``[buildenv]`` section, as a mapping.

    The values matter as well as the names: run() writes one profile per
    configuration to the same temp path, so the only thing that tells the
    captured profiles apart afterwards is the label run() itself put in
    ``XMS_TEST_ARTIFACTS_LABEL``.
    """
    section = profile_text.split("[buildenv]\n", 1)[1].split("\n[", 1)[0]
    return dict(line.split("=", 1) for line in section.splitlines() if "=" in line)


@patch_env({
    "AQUAPI_PASSWORD": "s3cret-value",
    "CONAN_PASSWORD_AQUAVEO": "conan-secret",
    "GITHUB_TOKEN": "gh-token",
}, clear=True)
@patch("xmsconan.package_tools.packager.subprocess.run")
def test_run_hands_conan_only_public_buildenv_keys(mock_run, tmp_path):
    """The profile run() prints and hands to conan carries only allow-listed keys.

    run() serializes a copy of each configuration with XMS_TEST_ARTIFACTS_LABEL
    added, so the profile conan echoes to the log is not the one the
    generate-time test above inspects. The temp profile is overwritten per
    configuration, so subprocess.run is replaced with a reader that captures
    each one at the moment `conan create` would have read it.

    The stand-in is a real CompletedProcess rather than a MagicMock: a mock
    answers every attribute the caller reaches for, so it would keep this test
    green through a change that starts reading a field conan never returned.
    """
    captured = []

    def capture(cmd, *args, **kwargs):
        if cmd[:2] == ["conan", "create"]:
            profile = Path(cmd[cmd.index("--profile") + 1]).read_text()
            buildenv = _buildenv(profile)
            captured.append((buildenv.get("XMS_TEST_ARTIFACTS_LABEL"), set(buildenv)))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    mock_run.side_effect = capture
    packager = XmsConanPackager("xmscore", artifacts_dir=str(tmp_path))
    packager.generate_configurations(system_platform="linux")

    packager.run()

    assert captured, "no conan create ran -- the assertions below would pass vacuously"
    # Asserted per profile rather than with `all(...)`: run() writes one per
    # configuration, and a failure has to name which of them carried the key
    # that does not belong.
    for label, keys in captured:
        assert label is not None, "a profile reached conan without run()'s own key, which is under test"
        outside = sorted(keys - PUBLIC_BUILDENV_KEYS)
        assert not outside, f"{label}: buildenv keys outside PUBLIC_BUILDENV_KEYS: {outside}"


def test_emitted_buildenv_keys_are_all_public():
    """Every name the matrix can emit, run()'s label included, is on the allow-list."""
    assert emitted_buildenv_keys() <= PUBLIC_BUILDENV_KEYS, (
        sorted(emitted_buildenv_keys() - PUBLIC_BUILDENV_KEYS)
    )


def test_serialize_profile_refuses_a_buildenv_name_outside_the_allow_list(tmp_path):
    """An off-list ``[buildenv]`` name stops the write instead of being dropped.

    The guard sits on the one path both profiles go through, so this one test
    covers `write_profiles` and `create_build_profile` together -- and covers
    a third writer added later, which is why the check lives there rather than
    in either caller.

    The file's absence is asserted alongside the raise, because refusing and
    filtering differ exactly there: a filter would leave a profile on disk
    that conan could still be handed, minus an entry nobody was told had been
    removed.
    """
    packager = _linux_packager()
    configuration = dict(packager.configurations[0])
    configuration["buildenv"] = dict(configuration["buildenv"], AQUAPI_PASSWORD="s3cret-value")
    path = tmp_path / "leaky.txt"

    with pytest.raises(ValueError, match="AQUAPI_PASSWORD"):
        profiles.serialize_profile(configuration, str(path), profile_options={})

    assert not path.exists()


# --- generator variants ---


VS_VARIANT = {
    "name": "vs",
    "platforms": ["windows"],
    "kinds": ["testing", "python"],
    "conf": {"tools.cmake.cmaketoolchain:generator": "Visual Studio 17 2022"},
}


@pytest.mark.parametrize("configuration,expected", [
    ({"os": "Windows", "options": {"testing": True}}, True),
    ({"os": "Windows", "options": {"pybind": True}}, True),
    ({"os": "Windows", "options": {}}, False),          # library kind is out of scope
    ({"os": "Linux", "options": {"testing": True}}, False),   # wrong platform
    ({"os": "Macos", "options": {"testing": True}}, False),
])
def test_variant_applies(configuration, expected):
    """A variant only matches the platforms and kinds it declares."""
    assert profiles.variant_applies(VS_VARIANT, configuration) is expected


def test_variant_without_filters_applies_everywhere():
    """Omitting platforms/kinds means the variant is unrestricted."""
    variant = {"name": "alt", "conf": {}}

    assert profiles.variant_applies(variant, {"os": "Linux", "options": {}})
    assert profiles.variant_applies(variant, {"os": "Windows", "options": {"testing": True}})


@pytest.mark.parametrize("configuration,expected", [
    ({"options": {"testing": True}}, "testing"),
    ({"options": {"pybind": True}}, "python"),
    ({"options": {"testing": True, "pybind": True}}, "testing"),
    ({"options": {}}, "library"),
])
def test_configuration_kind(configuration, expected):
    """Kind is derived from the testing/pybind options, testing taking precedence."""
    assert profiles.configuration_kind(configuration) == expected


def test_write_profiles_emits_scoped_variant_profiles(tmp_path):
    """A windows-scoped variant adds profiles only for the kinds it names."""
    packager = XmsConanPackager("xmscore", profile_variants=[VS_VARIANT])
    packager.generate_configurations("windows")

    packager.write_profiles(str(tmp_path))

    variant_names = sorted(n for n in (p.stem for p in tmp_path.iterdir()) if n.endswith("_vs"))
    kinds = sorted({n.split("_")[1] for n in variant_names})
    # library configurations are outside the variant's declared kinds
    assert kinds == ["python", "testing"], variant_names


def test_variant_profile_overlays_conf(tmp_path):
    """The variant's conf replaces the default generator in its own profile only."""
    packager = XmsConanPackager("xmscore", profile_variants=[VS_VARIANT])
    packager.generate_configurations("windows")

    packager.write_profiles(str(tmp_path))

    variant = next((p for p in tmp_path.iterdir() if p.stem.endswith("_vs")), None)
    base = next((p for p in tmp_path.iterdir()
                 if p.stem.startswith("windows_testing") and not p.stem.endswith("_vs")), None)
    assert variant is not None, sorted(p.stem for p in tmp_path.iterdir())
    assert base is not None, sorted(p.stem for p in tmp_path.iterdir())
    assert "generator=Visual Studio 17 2022" in variant.read_text()
    assert "generator=Ninja Multi-Config" in base.read_text()


def test_variant_does_not_apply_to_other_platforms(tmp_path):
    """A windows-scoped variant leaves the linux matrix untouched."""
    packager = XmsConanPackager("xmscore", profile_variants=[VS_VARIANT])
    packager.generate_configurations("linux")

    written = packager.write_profiles(str(tmp_path))

    assert written, "no profiles written -- the assertion below would pass vacuously"
    assert not any(p.stem.endswith("_vs") for p in tmp_path.iterdir())


def test_plan_profiles_matches_write_profiles(tmp_path):
    """The plan is exactly what gets written.

    The dry-run consumer of this plan is covered by
    tests/test_profile_generator.py; this pins the plan itself, which is what
    both consumers read.
    """
    packager = XmsConanPackager("xmscore", profile_variants=[VS_VARIANT])
    packager.generate_configurations("windows")

    planned = [entry.filename for entry in packager.plan_profiles()]
    written = packager.write_profiles(str(tmp_path))

    assert sorted(planned) == sorted(os.path.basename(w) for w in written)


# --- CMakePresets.json generation ---


def _recipe_class():
    """Import XmsConan2File lazily.

    Deliberately not a module-level import: xms_conan2_file imports the real
    conan package, and tests/test_xms_conan2_file.py installs MagicMock conan
    stubs with sys.modules.setdefault(), which silently no-ops if conan is
    already imported. A module-level import here collects first (alphabetically)
    and would disable those stubs for the whole run.
    """
    from xmsconan.xms_conan2_file import XmsConan2File
    return XmsConan2File


def _recipe_stub(generator, options=None, settings=None):
    """Minimal stand-in for the ConanFile surface _build_folder_name() touches.

    Binds the real method so the parity test exercises the shipped
    implementation rather than a copy of its logic.
    """
    recipe_class = _recipe_class()
    option_values = options or {}
    setting_values = settings or {}

    class _Conf:
        def get(self, name, default=None):
            if name == "tools.cmake.cmaketoolchain:generator":
                return generator
            return default

    class _Mapping:
        def __init__(self, values):
            self._values = values

        def get_safe(self, name):
            return self._values.get(name)

    class _Stub:
        _GENERATOR_FOLDER_SUFFIXES = recipe_class._GENERATOR_FOLDER_SUFFIXES
        _build_folder_name = recipe_class._build_folder_name

        def __init__(self):
            self.conf = _Conf()
            self.options = _Mapping(option_values)
            self.settings = _Mapping(setting_values)

    return _Stub()


def test_generator_folder_suffixes_match_recipe():
    """The recipe's standalone copy of the suffix table matches constants."""
    assert _recipe_class()._GENERATOR_FOLDER_SUFFIXES == GENERATOR_FOLDER_SUFFIXES


@pytest.mark.parametrize("generator,options,settings,kind,discriminators,expected_folder", [
    pytest.param("Ninja Multi-Config", {}, {}, "library", [],
                 "build_library_ninja", id="library"),
    pytest.param("Ninja Multi-Config", {"testing": True}, {}, "testing", [],
                 "build_testing_ninja", id="testing"),
    pytest.param("Ninja Multi-Config", {"pybind": True, "python_version": "3.13"}, {},
                 "python", ["py313"], "build_python_ninja_py313", id="python"),
    pytest.param("Visual Studio 17 2022", {"testing": True}, {}, "testing", [],
                 "build_testing_vs", id="testing-vs"),
    pytest.param("Unix Makefiles", {}, {}, "library", [],
                 "build_library_make", id="library-make"),
    # The axes the Windows matrix fans out over, and the reason this test exists
    # in its current form: these four used to collapse onto build_library_ninja.
    pytest.param("Ninja Multi-Config", {}, {"compiler.runtime": "static"},
                 "library", ["static"], "build_library_ninja_static", id="static"),
    pytest.param("Ninja Multi-Config", {}, {"compiler.runtime": "dynamic"},
                 "library", ["dynamic"], "build_library_ninja_dynamic", id="dynamic"),
    pytest.param("Ninja Multi-Config", {"wchar_t": "typedef"}, {"compiler.runtime": "static"},
                 "library", ["typedef", "static"], "build_library_ninja_typedef_static",
                 id="wchar-and-runtime"),
    pytest.param("Ninja Multi-Config", {"wchar_t": "builtin"}, {},
                 "library", [], "build_library_ninja", id="builtin-wchar-omitted"),
    pytest.param(None, {}, {}, None, [], "build", id="no-generator"),
])
def test_recipe_build_folder_matches_constants(generator, options, settings, kind,
                                               discriminators, expected_folder):
    """Recipe and generated presets agree on the build folder.

    They must: the presets' binaryDir points at the folder the recipe creates,
    and the recipe cannot import from xmsconan (it is copied standalone), so the
    logic is duplicated and this pins the two together. Both the kind and the
    discriminators are written out rather than computed, so a change to the
    naming rule shows up here as a literal diff instead of being reproduced by
    the expectation.
    """
    recipe_folder = _recipe_stub(generator, options, settings)._build_folder_name()

    assert recipe_folder == expected_folder
    assert build_folder_for_generator(generator, kind, discriminators) == expected_folder


def test_build_folder_rejects_a_bare_string_of_discriminators():
    """A bare str is a sequence, so it would splat one folder segment per char.

    `build_library_ninja_s_t_a_t_i_c` is a plausible-looking wrong answer, and
    this function exists because plausible-looking wrong folder names are what
    the collision it fixes produced.
    """
    with pytest.raises(TypeError, match="sequence of strings"):
        build_folder_for_generator("Ninja Multi-Config", "library", "static")


@pytest.mark.parametrize("discriminator,expected_folder", [
    pytest.param("3.13", "build_library_ninja_3-13", id="dot"),
    pytest.param("msvc 194", "build_library_ninja_msvc-194", id="space"),
    pytest.param("../escape", "build_library_ninja_escape", id="separator"),
])
def test_build_folder_slugs_discriminators(discriminator, expected_folder):
    """Discriminators are slugged like the generator suffix, not interpolated raw.

    Nothing reaching this today carries a separator -- the values are matrix
    enums plus a regex-checked python version -- so this pins the guarantee for
    whatever axis is added next rather than a bug that exists now.
    """
    folder = build_folder_for_generator("Ninja Multi-Config", "library", [discriminator])

    assert folder == expected_folder


@pytest.mark.parametrize("system_platform", ["linux", "windows", "darwin"])
def test_every_configure_preset_gets_its_own_binary_dir(system_platform):
    """No two configure presets configure into the same directory.

    The regression this pins: the folder name was derived from the build kind
    alone, but the Windows matrix also fans out over compiler.runtime and
    wchar_t, so four library configurations and two testing configurations
    landed on build_library_ninja and build_testing_ninja respectively. Nothing
    complained -- they share a generator, so CMake reconfigures in place -- and
    each configure silently overwrote the previous one's toolchain.
    """
    document = _packager_for(system_platform).plan_cmake_presets()

    binary_dirs = [p["binaryDir"] for p in document["configurePresets"]]
    duplicates = sorted({folder for folder in binary_dirs if binary_dirs.count(folder) > 1})
    assert binary_dirs, "no presets planned"
    assert duplicates == []


def test_windows_matrix_fans_out_past_one_preset_per_kind():
    """Windows really does produce several presets per kind.

    Guards the test above from passing vacuously: if the matrix ever collapsed
    to one configuration per kind, uniqueness would hold for the wrong reason
    and the collision could return unnoticed.
    """
    document = _packager_for("windows").plan_cmake_presets()

    library = [p for p in document["configurePresets"] if p["name"].startswith("library")]
    assert len(library) > 1


def test_plan_cmake_presets_one_configure_preset_per_kind():
    """Each build kind gets its own configure preset and its own binaryDir."""
    document = _linux_packager().plan_cmake_presets()

    names = sorted(p["name"] for p in document["configurePresets"])
    binary_dirs = [p["binaryDir"] for p in document["configurePresets"]]
    assert names == ["library", "python-py313", "testing"]
    assert len(set(binary_dirs)) == len(binary_dirs)


def test_multi_config_generator_collapses_build_types():
    """Debug and Release share a configure preset and differ as build presets."""
    document = _linux_packager().plan_cmake_presets()

    library = next(p for p in document["configurePresets"] if p["name"] == "library")
    library_builds = sorted(b["name"] for b in document["buildPresets"]
                            if b["configurePreset"] == "library")
    assert library["cacheVariables"]["CMAKE_CONFIGURATION_TYPES"] == "Debug;Release"
    assert library_builds == ["library-debug", "library-release"]


def test_preset_toolchain_lives_in_its_binary_dir():
    """Every preset's toolchain path sits under that preset's own binaryDir."""
    document = _linux_packager().plan_cmake_presets()

    for preset in document["configurePresets"]:
        assert preset["toolchainFile"].startswith(preset["binaryDir"] + "/")


def test_coverage_mode_bakes_xms_coverage_into_every_configure_preset():
    """Coverage generation writes XMS_COVERAGE into the preset cache.

    A raw `cmake --preset` build never runs the recipe's build(), so the
    coverage *option* cannot reach it — and the generated CMakeLists.txt no
    longer reads $ENV{XMS_COVERAGE}. The regenerated preset is the carrier
    for that flow (xmsvtk's scripts/coverage.py regenerates with
    XMS_COVERAGE=1 set, then configures through the preset).
    """
    document = _linux_packager(coverage=True).plan_cmake_presets()

    assert document["configurePresets"], "no presets planned"
    for preset in document["configurePresets"]:
        assert preset["cacheVariables"].get("XMS_COVERAGE") == "1", (
            f"preset {preset['name']!r} lost the coverage cache variable"
        )


def test_normal_generation_writes_an_explicit_zero_into_presets():
    """Without coverage mode every preset pins XMS_COVERAGE to "0".

    Merely omitting the key is not enough: a CMake cache variable persists
    across reconfigures, so a build dir configured once in coverage mode
    would stay instrumented after a normal regeneration. The explicit "0"
    (falsey to CMake's `if (XMS_COVERAGE)`) overwrites the stale entry.
    """
    document = _linux_packager().plan_cmake_presets()

    assert document["configurePresets"], "no presets planned"
    for preset in document["configurePresets"]:
        assert preset["cacheVariables"].get("XMS_COVERAGE") == "0"


@patch_env(clear=True)
def test_create_build_profile_renders_coverage_as_consumer_scoped():
    """The coverage option serializes as `&:coverage=True` in the profile.

    The `&:` prefix is the load-bearing half of the design: it scopes the
    option to the library being built, so dependency recipes — which declare
    no coverage option — are neither rebuilt instrumented nor fail on an
    unknown option. And the retired XMS_COVERAGE ride-along must not come
    back in [buildenv].
    """
    p = XmsConanPackager("xmscore", coverage=True)
    p.generate_configurations(system_platform="linux")

    # Not configurations[0] -- instrumentation is selective now, and the
    # first configuration may well be a leg that is deliberately optimized.
    instrumented = next(
        c for c in p.configurations if c["options"].get("coverage"))
    profile_path = p.create_build_profile(instrumented)
    with open(profile_path, "r") as f:
        content = f.read()

    assert "&:coverage=True" in content
    assert "XMS_COVERAGE" not in content


def test_write_cmake_presets_skipped_without_generator(tmp_path):
    """With no generator pinned there is nothing to express, so no file."""
    packager = _linux_packager(profile_conf={})

    assert packager.write_cmake_presets(str(tmp_path / "CMakePresets.json")) is None
    assert not (tmp_path / "CMakePresets.json").exists()


def test_write_cmake_presets_is_valid_json(tmp_path):
    """The written document parses and carries the presets schema version."""
    path = tmp_path / "CMakePresets.json"

    _linux_packager().write_cmake_presets(str(path))

    document = json.loads(path.read_text())
    assert document["version"] == 6
    assert document["configurePresets"]


# --- single-config generators ---

#: A single-config generator, which Conan's cmake_layout lays out differently
#: from the Ninja Multi-Config default every other test here exercises.
NINJA_SINGLE_CONF = {"tools.cmake.cmaketoolchain:generator": "Ninja"}


def test_single_config_presets_get_their_own_binary_dir():
    """Debug and Release are separate presets with separate folders.

    Conan's cmake_layout appends the build type for a single-config generator,
    so two presets sharing one binaryDir would reconfigure over each other.
    """
    document = _linux_packager(profile_conf=NINJA_SINGLE_CONF).plan_cmake_presets()

    library = sorted(p["binaryDir"] for p in document["configurePresets"]
                     if p["name"].startswith("library"))

    assert library == ["build_library_ninja/Debug", "build_library_ninja/Release"]


def test_single_config_preset_toolchain_matches_cmake_layout():
    """The toolchain path names the file cmake_layout actually writes."""
    document = _linux_packager(profile_conf=NINJA_SINGLE_CONF).plan_cmake_presets()

    library = next((p for p in document["configurePresets"] if p["name"] == "library-debug"), None)

    assert library is not None, sorted(p["name"] for p in document["configurePresets"])
    assert library["toolchainFile"] == "build_library_ninja/Debug/generators/conan_toolchain.cmake"


def test_single_config_presets_pin_the_build_type():
    """A single-config preset carries CMAKE_BUILD_TYPE; multi-config does not."""
    single = _linux_packager(profile_conf=NINJA_SINGLE_CONF).plan_cmake_presets()
    multi = _linux_packager().plan_cmake_presets()

    single_debug = next(p for p in single["configurePresets"] if p["name"] == "library-debug")
    multi_library = next(p for p in multi["configurePresets"] if p["name"] == "library")

    assert single_debug["cacheVariables"]["CMAKE_BUILD_TYPE"] == "Debug"
    assert "CMAKE_BUILD_TYPE" not in multi_library["cacheVariables"]


def test_install_prefix_is_anchored_to_the_preset_file():
    """CMAKE_INSTALL_PREFIX does not depend on the invoking directory."""
    document = _linux_packager().plan_cmake_presets()

    prefixes = {p["cacheVariables"]["CMAKE_INSTALL_PREFIX"] for p in document["configurePresets"]}

    assert prefixes == {"${sourceDir}/_install"}


def test_presets_carry_no_bookkeeping_keys():
    """Only real preset fields are serialized."""
    document = _linux_packager().plan_cmake_presets()

    assert not [key for preset in document["configurePresets"]
                for key in preset if key.startswith("_")]


# --- profile_variants validation ---


@pytest.mark.parametrize("variant,expected_message", [
    pytest.param({"conf": {}}, 'must have a non-empty "name"', id="missing-name"),
    pytest.param({"name": ""}, 'must have a non-empty "name"', id="blank-name"),
    pytest.param({"name": "vs", "platform": ["windows"]}, "unknown key", id="unknown-key"),
    pytest.param({"name": "vs", "platforms": ["macos"]}, "unknown platforms", id="unknown-platform"),
    pytest.param({"name": "vs", "kinds": ["tests"]}, "unknown kinds", id="unknown-kind"),
    pytest.param({"name": "vs", "conf": "generator=Ninja"}, 'non-table "conf"', id="conf-not-table"),
    pytest.param("vs", "must be tables", id="not-a-table"),
])
def test_profile_variants_are_validated(variant, expected_message):
    """A malformed variant is rejected where it is declared, not where it is used.

    Both failure modes are otherwise invisible: a missing name raises a bare
    KeyError deep in plan_profiles, and a misspelled filter raises nothing at
    all -- the variant is simply never emitted.
    """
    with pytest.raises(ValueError, match=expected_message):
        XmsConanPackager("xmscore", profile_variants=[variant])


def test_profile_variants_error_lists_the_accepted_platforms():
    """The message names the accepted spellings, which appear in no other doc."""
    with pytest.raises(ValueError, match="linux, mac_os, windows"):
        XmsConanPackager("xmscore", profile_variants=[{"name": "vs", "platforms": ["macos"]}])


def test_valid_profile_variant_is_accepted():
    """The documented shape passes validation unchanged."""
    packager = XmsConanPackager("xmscore", profile_variants=[VS_VARIANT])

    assert packager._profile_variants == [VS_VARIANT]


def test_module_plan_profiles_resolves_raw_input():
    """The module ``plan_profiles`` resolves ``profile_conf`` and ``profile_variants`` itself.

    As the packager's constructor does, so a caller without a packager can
    hand it the values as ``build.toml`` spells them: no ``[conf]`` table
    for the default, and the variant list as written.
    """
    packager = _packager_for("windows", profile_variants=[VS_VARIANT])

    plan = profiles.plan_profiles(packager.configurations, profile_variants=[VS_VARIANT])

    assert plan == packager.plan_profiles()
    assert {entry.conf["tools.cmake.cmaketoolchain:generator"] for entry in plan} == {
        "Ninja Multi-Config", "Visual Studio 17 2022"}


def test_module_plan_profiles_rejects_an_unknown_variant_key():
    """A raw variant list gets the same validation the packager's constructor gives it."""
    packager = _linux_packager()

    with pytest.raises(ValueError, match="unknown key"):
        profiles.plan_profiles(packager.configurations, profile_variants=[{"name": "vs", "platform": ["linux"]}])


# --- colliding profile stems ---


def test_colliding_stems_are_disambiguated(tmp_path):
    """Two configurations with the same stem both survive, rather than one overwriting the other.

    profile_name() only names the settings it knows to be discriminating, so a
    matrix that varies something else collides. The suffix is a safety net: it
    keeps both profiles on disk, and its presence means profile_name is missing
    a discriminator.
    """
    packager = XmsConanPackager("xmscore")
    packager.generate_configurations("linux")
    # Same platform, kind and build type, differing only in a setting that
    # profile_name does not encode.
    duplicate = dict(packager.configurations[0])
    duplicate["compiler.version"] = "13"
    packager._configurations = [packager.configurations[0], duplicate]

    written = [os.path.basename(path) for path in packager.write_profiles(str(tmp_path))]

    assert sorted(written) == ["linux_library_release.txt", "linux_library_release_2.txt"]


# --- extract_wheel: which pybind package's wheel gets staged ---


def _conan_list_json(*packages):
    """Build a ``conan list --format=json`` payload for one recipe revision.

    Args:
        packages: ``(package_id, build_type, python_version)`` triples, all in
            the same revision -- which is the case this exists to exercise,
            since every binary in a revision shares its timestamp.
    """
    return json.dumps({
        "Local Cache": {
            "xmscore/1.0": {
                "revisions": {
                    "rev1": {
                        "timestamp": 1700000000.0,
                        "packages": {
                            pid: {
                                "info": {
                                    "options": {"pybind": "True", "python_version": py},
                                    "settings": {"build_type": build_type},
                                }
                            }
                            for pid, build_type, py in packages
                        },
                    }
                }
            }
        }
    })


def _fake_conan(list_json, cache_root):
    """Return a subprocess.run stub answering ``conan list`` and ``conan cache path``."""
    def run(cmd, *_args, **_kwargs):
        result = MagicMock()
        result.returncode = 0
        if cmd[1] == "list":
            result.stdout = list_json
        else:  # conan cache path <ref>:<pid>
            result.stdout = os.path.join(cache_root, cmd[3].split(":")[1])
        return result
    return run


def _seed_package(cache_root, pid, wheel_name):
    """Create a fake package folder holding one wheel."""
    dist = os.path.join(cache_root, pid, "dist")
    os.makedirs(dist, exist_ok=True)
    with open(os.path.join(dist, wheel_name), "w", encoding="utf-8") as handle:
        handle.write("wheel")


@patch_env(clear=True)
def test_extract_wheel_prefers_the_release_build(tmp_path):
    """With a Release and a Debug pybind package, the Release wheel is staged.

    Both carry a wheel, both share the recipe revision's timestamp, and the two
    wheel filenames are identical -- so before build_type entered the decision
    the winner was whichever package-id hash sorted higher, and nothing
    downstream could tell which one had been published.
    """
    cache_root = str(tmp_path / "cache")
    # 'aaa' sorts below 'zzz', so the Debug id would win a hash-order tie.
    _seed_package(cache_root, "zzz", "xmscore-1.0-cp313-cp313-win_amd64.whl")
    _seed_package(cache_root, "aaa", "xmscore-1.0-cp313-cp313-win_amd64.whl")
    list_json = _conan_list_json(("aaa", "Release", "3.13"), ("zzz", "Debug", "3.13"))

    packager = XmsConanPackager("xmscore", python_versions=["3.13"])
    out_dir = str(tmp_path / "wheelhouse")
    with patch("xmsconan.package_tools.packager.subprocess.run",
               side_effect=_fake_conan(list_json, cache_root)) as run:
        assert packager.extract_wheel(out_dir, version="1.0") is True

    # The Release package's path is the one that was resolved and copied.
    resolved = [call.args[0][3] for call in run.call_args_list if call.args[0][1] == "cache"]
    assert resolved == ["xmscore/1.0:aaa"]


@patch_env(clear=True)
def test_extract_wheel_warns_when_only_a_debug_build_exists(tmp_path, capsys):
    """A Debug-only wheel is still staged, but not silently.

    Preferring Release must not turn into dropping the only wheel there is --
    that would be a green build with an empty wheelhouse.

    Tagged manylinux, not win_amd64: a Windows Debug pybind build produces no
    wheel at all, so that artifact cannot exist. The packager copies ``*.whl``
    and never parses the tag, so this only keeps the fixture describing a state
    that is reachable.
    """
    cache_root = str(tmp_path / "cache")
    _seed_package(cache_root, "ddd", "xmscore-1.0-cp313-cp313-manylinux_2_28_x86_64.whl")
    list_json = _conan_list_json(("ddd", "Debug", "3.13"))

    packager = XmsConanPackager("xmscore", python_versions=["3.13"])
    with patch("xmsconan.package_tools.packager.subprocess.run",
               side_effect=_fake_conan(list_json, cache_root)):
        assert packager.extract_wheel(str(tmp_path / "wheelhouse"), version="1.0") is True

    out = capsys.readouterr().out
    assert "Debug build" in out


@patch_env(clear=True)
def test_extract_wheel_keeps_one_wheel_per_python_version(tmp_path):
    """Two python versions each get their own Release wheel."""
    cache_root = str(tmp_path / "cache")
    _seed_package(cache_root, "p310", "xmscore-1.0-cp310-cp310-win_amd64.whl")
    _seed_package(cache_root, "p313", "xmscore-1.0-cp313-cp313-win_amd64.whl")
    list_json = _conan_list_json(("p310", "Release", "3.10"), ("p313", "Release", "3.13"))

    packager = XmsConanPackager("xmscore", python_versions=["3.10", "3.13"])
    out_dir = str(tmp_path / "wheelhouse")
    with patch("xmsconan.package_tools.packager.subprocess.run",
               side_effect=_fake_conan(list_json, cache_root)):
        assert packager.extract_wheel(out_dir, version="1.0") is True

    assert sorted(os.listdir(out_dir)) == [
        "xmscore-1.0-cp310-cp310-win_amd64.whl",
        "xmscore-1.0-cp313-cp313-win_amd64.whl",
    ]


# --- matrix restrictions that would build no module ---


@patch_env(clear=True)
def test_matrix_static_only_runtime_is_rejected():
    """A static-only restriction leaves no pybind configuration, so it is refused.

    _pybind_variants only fans out from dynamic-runtime msvc configurations, so
    this produced 6 configurations with no module and no wheel. Downstream that
    is an opaque "No .whl files found" from the repair step, or -- with
    windows_wheel_repair off -- a green pipeline that publishes nothing.
    """
    packager = XmsConanPackager("xmscore", matrix={"compiler_runtime": ["static"]})
    with pytest.raises(ValueError, match="no dynamic-runtime configuration"):
        packager.generate_configurations(system_platform="windows")


@patch_env(clear=True)
def test_matrix_static_only_runtime_is_inert_on_linux():
    """The rejection is msvc-specific: linux declares no compiler.runtime at all."""
    packager = XmsConanPackager("xmscore", matrix={"compiler_runtime": ["static"]})
    configs = packager.generate_configurations(system_platform="linux")
    assert [c for c in configs if c["options"]["pybind"]]


@patch_env(clear=True)
def test_debug_pybind_fans_out_across_every_python_version():
    """Debug+pybind fans out per python version, like Release does.

    A single-version matrix cannot tell "Debug fans out" from "Debug gets one
    version", so this asserts all four (build_type, python_version) pairs.
    """
    packager = XmsConanPackager(
        "xmscore", python_versions=["3.10", "3.13"],
        matrix={"pybind_build_types": ["Release", "Debug"]},
    )
    configs = packager.generate_configurations(system_platform="windows")

    pybind = [c for c in configs if c["options"]["pybind"]]
    pairs = {(c["build_type"], c["options"]["python_version"]) for c in pybind}
    assert pairs == {
        ("Release", "3.10"), ("Release", "3.13"),
        ("Debug", "3.10"), ("Debug", "3.13"),
    }


@patch_env(clear=True)
def test_empty_matrix_table_matches_no_matrix_at_all():
    """The generated build.py passes CONAN_MATRIX = {} for most libraries.

    That literal is the production default, while the tests above cover None and
    populated tables -- equivalent today, and worth pinning so it stays so.
    """
    default = XmsConanPackager("xmscore", python_versions=["3.13"])
    explicit = XmsConanPackager("xmscore", python_versions=["3.13"], matrix={})

    from_default = default.generate_configurations(system_platform="windows")
    from_explicit = explicit.generate_configurations(system_platform="windows")
    assert from_default == from_explicit


@patch_env(clear=True)
def test_test_shards_without_an_artifacts_dir_is_refused():
    """Sharding with nowhere to shard from would run no tests and still pass.

    `shard_this` alone exports XMS_SKIP_CXX_TESTS=1 for every testing
    configuration, but the shard run is gated on an artifacts_dir as well. With
    the flag and without the directory the recipe therefore skips the C++
    suite, nothing replaces it, and build.py exits 0 having executed no test at
    all -- the exact green-but-empty result the shard runner exists to prevent.
    """
    with pytest.raises(ValueError, match="artifacts_dir"):
        XmsConanPackager("xmscore", test_shards=4)


@patch_env(clear=True)
def test_one_shard_without_an_artifacts_dir_is_still_allowed():
    """test_shards=1 means no sharding, so it has nothing to stage and read back."""
    p = XmsConanPackager("xmscore", test_shards=1)

    assert p is not None


def test_only_msvc_version_reads_the_windows_rows():
    """The three Windows matrices, which is the whole question it answers.

    `xmsconan job deploy` restricts a Windows publish to this value rather than
    to a literal rendered into the CI file, so the reading has to stay here for
    a toolchain bump to reach the upload at all.
    """
    assert only_msvc_version("windows") == "194"
    assert only_msvc_version(VS2019_PLATFORM_KEY) == MSVC_VS2019_VERSION
    assert only_msvc_version(VS2026_PLATFORM_KEY) == MSVC_VS2026_VERSION


def test_the_vs2026_row_differs_from_msvc_194_only_in_its_compiler_version():
    """The msvc 195 legs build what the msvc 194 legs build, with the newer compiler.

    The row is written out rather than derived, like its VS2019 sibling, so
    this is what keeps an edit to one Windows row from silently skipping the
    other -- and two Windows jobs publishing different sets of configurations.
    """
    windows = dict(build_matrix.configurations["windows"])
    vs2026 = dict(build_matrix.configurations[VS2026_PLATFORM_KEY])

    assert vs2026.pop("compiler.version") == [MSVC_VS2026_VERSION]
    windows.pop("compiler.version")
    assert vs2026 == windows


def test_only_msvc_version_refuses_a_row_that_is_not_msvc():
    """Answering for `linux` would hand a Windows publish gcc's version.

    And that failure is the silent one this function exists to remove one level
    up: `conan upload -p compiler.version=13` matches nothing and exits 0
    having published no binaries at all. The name says msvc, so the row has to.
    """
    with pytest.raises(ValueError, match="not msvc"):
        only_msvc_version("linux")


def test_only_msvc_version_names_an_unknown_key_rather_than_raising_keyerror():
    """A KeyError from a dict lookup reads as a bug in this module.

    Every other refusal here is a ValueError carrying what was wrong and what
    the alternatives are; a bare key name is neither.
    """
    with pytest.raises(ValueError, match="windows-vs2019"):
        only_msvc_version("windows-vs2019")
