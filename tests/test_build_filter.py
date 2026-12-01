"""Tests for generator_tools.build_filter."""
import pytest

from xmsconan.build_toml import BuildToml, CiTable, MatrixTable
from xmsconan.generator_tools.build_filter import (
    _name_build_jobs,
    ci_build_jobs,
    ci_filter_effects,
    CI_JOB_SETTINGS,
    ci_python_versions,
    coverage_conflicts,
    DEFAULT_CI_BUILD_TYPES,
    empty_ci_jobs,
    empty_platform_jobs,
    empty_release_legs,
    EmptyReleaseLeg,
    GITHUB_JOB_PLATFORMS,
    load_build_filter,
)
from xmsconan.package_tools.matrix import (
    configurations,
    COVERAGE_PYBIND_BUILD_TYPE,
)


# --- load_build_filter ---


def test_load_build_filter_defaults_to_empty():
    """A build.toml with no [filter] table yields no restriction."""
    config = BuildToml(library_name="xmscore")
    assert load_build_filter(config) == {}


def test_load_build_filter_returns_table():
    """A valid table comes back as-is."""
    build_filter = {"build_type": "Release", "options": {"pybind": False}}
    config = BuildToml(library_name="xmscore", filter=build_filter)
    assert load_build_filter(config) == build_filter


def test_load_build_filter_reports_build_toml_context():
    """Validation errors name build.toml so the fix location is obvious."""
    config = BuildToml(library_name="xmscore", filter={"pybind": True})
    with pytest.raises(ValueError, match=r"Invalid \[filter\] table in build.toml"):
        load_build_filter(config)


def test_load_build_filter_rejects_filter_matching_nothing():
    """Individually valid options that cannot hold at once fail at generation.

    No generated configuration sets both ``testing`` and ``pybind``, so this
    filter empties the matrix on every platform — previously that surfaced only
    as an exit-1 from every CI leg, after the workflow had been committed.
    """
    config = BuildToml(library_name="xmscore", filter={"options": {"testing": True, "pybind": True}})
    with pytest.raises(ValueError, match="matches no configuration on any platform"):
        load_build_filter(config)


def test_load_build_filter_rejects_python_version_outside_ci_versions():
    """A python_version pin nothing builds is rejected rather than dropping the wheel.

    The matrix stays non-empty (every non-pybind configuration survives), so
    only the pybind-specific check catches this one.
    """
    config = BuildToml(library_name="xmscore", filter={"options": {"python_version": "3.9"}})
    with pytest.raises(ValueError, match="matches no pybind configuration"):
        load_build_filter(config)


def test_load_build_filter_accepts_python_version_from_ci_config():
    """A pin that [ci].python_versions does build is accepted."""
    config = BuildToml(
        library_name="xmscore",
        ci=CiTable(python_versions=["3.10", "3.13"]),
        filter={"options": {"python_version": "3.10"}},
    )
    assert load_build_filter(config) == {"options": {"python_version": "3.10"}}


@pytest.mark.parametrize("build_filter,expected", [
    pytest.param({"compiler.cppstd": "17"}, ["mac", "linux"], id="cppstd-msvc-only"),
    pytest.param({"compiler.libcxx": "libc++"}, ["linux"], id="libcxx-apple-only"),
])
def test_empty_ci_jobs_covers_the_cppstd_and_libcxx_pins(build_filter, expected):
    """Cppstd and libcxx are documented filter keys, so they must be accounted for.

    They differ per platform (gnu17 vs 17, libstdc++11 vs libc++) and Windows
    declares no libcxx at all, so pinning one empties some job blocks and is a
    no-op for others. Leaving them out of CI_JOB_SETTINGS made those jobs go
    unwarned -- the matrix stays non-empty on the platform that matches, so
    load_build_filter does not reject them either.
    """
    emitted = ["mac", "linux", "windows"]

    assert empty_ci_jobs(build_filter, "github", emitted) == expected


def test_ci_job_settings_match_the_platform_matrix():
    """Every fixed job setting is a value that platform's configurations emit.

    Hand-listed job settings drift from the matrix silently: a wrong value makes
    empty_ci_jobs warn about a healthy job or stay quiet about a dead one, and
    nothing else would notice.
    """
    platform_of = {
        "mac": "darwin", "linux": "linux", "linux-arm": "linux", "windows": "windows",
        "windows-vs2026": "windows_vs2026",
        "Conan Build": "linux", "Conan Build - Windows": "windows",
    }

    for ci_type, jobs in CI_JOB_SETTINGS.items():
        for job_name, settings in jobs.items():
            emitted = configurations[platform_of[job_name]]
            for key, value in settings.items():
                # linux-arm runs the Linux configuration block on an ARM runner,
                # so its arch is the one setting that is not the block's own.
                if key == "arch" and job_name == "linux-arm":
                    continue
                assert key in emitted, f"{ci_type}/{job_name}: {key} is not a setting"
                assert value in emitted[key], (
                    f"{ci_type}/{job_name}: {key}={value!r} not in {emitted[key]}"
                )


def test_load_build_filter_accepts_a_buildenv_pin():
    """A [filter.buildenv] pin is not judged unbuildable at generation time.

    Those values come from the environment doing the generating -- XMS_VERSION
    and CI_COMMIT_TAG are os.getenv in generate_configurations, and
    XMS_TEST_ARTIFACTS_LABEL is added per configuration by run() -- so at
    generation time they are None or absent. Checking them for emptiness
    rejected every buildenv pin, making a documented feature unusable.

    The AQUAPI_* credentials are not pinnable here and never were: they are
    kept out of [buildenv] entirely, so they are not names the profiles set.
    """
    for name in ("XMS_VERSION", "PYTHON_TARGET_VERSION", "XMS_TEST_ARTIFACTS_LABEL"):
        config = BuildToml(library_name="xmscore", filter={"buildenv": {name: "1"}})

        assert load_build_filter(config) == {"buildenv": {name: "1"}}


def test_load_build_filter_rejects_a_coverage_pin():
    """[filter.options] coverage in build.toml is rejected with a targeted message.

    Normal builds omit the coverage option — only `xmsconan coverage` runs
    emit it — so a permanent pin would exclude every normal configuration.
    Without this check the generic emptiness error blames "options that
    cannot hold at once" and points nowhere near the pin.
    """
    config = BuildToml(library_name="xmscore",
                       filter={"options": {"coverage": True}})

    with pytest.raises(ValueError, match="xmsconan coverage"):
        load_build_filter(config)


def test_load_build_filter_still_rejects_settings_beside_a_buildenv_pin():
    """Skipping buildenv must not smuggle an impossible options table past the check."""
    config = BuildToml(library_name="xmscore", filter={
        "buildenv": {"XMS_VERSION": "1"},
        "options": {"testing": True, "pybind": True},
    })

    with pytest.raises(ValueError, match="matches no configuration"):
        load_build_filter(config)


def test_load_build_filter_rejects_a_runtime_matrix_excludes():
    """[matrix] and [filter] can each be valid and together build nothing.

    compiler.runtime is Windows-only, so the all-platforms emptiness check can't
    see this: the pin is a no-op on Linux and macOS, which stay non-empty.
    """
    config = BuildToml(
        library_name="xmscore",
        matrix=MatrixTable(compiler_runtime=("dynamic",)),
        filter={"compiler.runtime": "static"},
    )

    with pytest.raises(ValueError, match="builds only"):
        load_build_filter(config)


def test_load_build_filter_accepts_a_runtime_the_matrix_keeps():
    """The same pin is fine when [matrix] still builds it."""
    config = BuildToml(
        library_name="xmscore",
        matrix=MatrixTable(compiler_runtime=("dynamic", "static")),
        filter={"compiler.runtime": "static"},
    )

    assert load_build_filter(config) == {"compiler.runtime": "static"}


def test_load_build_filter_checks_the_filter_against_the_narrowed_matrix():
    """A pybind build_type [matrix] adds is buildable, and one it omits is not.

    Validating against the unnarrowed fan-out gets this wrong in both
    directions: it accepts a filter that builds nothing, and rejects one that
    builds fine.
    """
    debug_pybind = {"build_type": "Debug", "options": {"pybind": True}}

    narrowed = BuildToml(library_name="xmscore", filter=debug_pybind)
    with pytest.raises(ValueError, match="matches no configuration"):
        load_build_filter(narrowed)

    widened = BuildToml(
        library_name="xmscore",
        matrix=MatrixTable(pybind_build_types=("Release", "Debug")),
        filter=debug_pybind,
    )
    assert load_build_filter(widened) == debug_pybind


def test_ci_python_versions_defaults_to_the_packager_default():
    """With no [ci] table the union is the one version the packager builds anyway."""
    absent = BuildToml(library_name="xmscore")
    explicit = BuildToml(library_name="xmscore", ci=CiTable(python_versions=["3.13"]))
    assert ci_python_versions(absent) == ["3.13"]
    assert ci_python_versions(explicit) == ["3.13"]


def test_ci_python_versions_unions_the_per_platform_keys():
    """Every [ci] python list counts, sorted numerically rather than lexically.

    linux_python_versions and mac_python_versions override python_versions for
    their platform, so a version named only there is still built.
    """
    config = BuildToml(library_name="xmscore", ci=CiTable(
        python_versions=["3.13"],
        linux_python_versions=["3.14"],
        mac_python_versions=["3.9"],
    ))

    assert ci_python_versions(config) == ["3.9", "3.13", "3.14"]


def test_load_build_filter_accepts_python_version_from_a_platform_key():
    """A pin only linux_python_versions names is accepted, not rejected.

    Validating against [ci].python_versions alone would fail `xmsconan gen` on a
    build.toml whose Linux legs really do build that ABI.
    """
    config = BuildToml(
        library_name="xmscore",
        ci=CiTable(python_versions=["3.13"], linux_python_versions=["3.13", "3.14"]),
        filter={"options": {"python_version": "3.14"}},
    )

    assert load_build_filter(config) == {"options": {"python_version": "3.14"}}


# --- ci_filter_effects ---


def _matrix(**keys):
    """A MatrixTable spelled with the file's lists, built without the reader's validator."""
    return MatrixTable(**{key: tuple(value) if isinstance(value, list) else value for key, value in keys.items()})


def _effects(build_filter, matrix=None):
    """Measure a filter the way generate_ci does, through load_build_filter."""
    config = BuildToml(library_name="xmscore", filter=build_filter, matrix=_matrix(**(matrix or {})))
    build_filter = load_build_filter(config)
    return ci_filter_effects(build_filter, config)


@pytest.mark.parametrize("build_filter,expected", [
    pytest.param({}, ["Release", "Debug"], id="no-filter"),
    pytest.param({"build_type": "Release"}, ["Release"], id="pinned-release"),
    pytest.param({"build_type": "Debug"}, ["Debug"], id="pinned-debug"),
    # A pybind-only filter pins no build_type, but the default
    # [matrix].pybind_build_types is Release-only, so the Debug leg would select
    # zero configurations and build.py would exit 1 on a required check.
    pytest.param({"options": {"pybind": True}}, ["Release"], id="pybind-required"),
    pytest.param({"options": {"python_version": "3.13"}}, ["Release"], id="python-version-pin"),
    # testing variants exist for both build types, so neither leg is empty.
    pytest.param({"options": {"testing": True}}, ["Release", "Debug"], id="testing-required"),
])
def test_ci_build_types_follow_what_survives(build_filter, expected):
    """The CI matrix keeps a build type only when configurations survive on it.

    Keying on whether `build_type` was pinned left a leg that builds nothing
    whenever some *other* key excluded a whole build type's configurations.
    """
    assert _effects(build_filter)["build_types"] == expected


def test_ci_build_types_widen_with_the_matrix_table():
    """A Debug pybind leg is legitimate once [matrix] asks for Debug modules."""
    effects = _effects({"options": {"pybind": True}},
                       matrix={"pybind_build_types": ["Release", "Debug"]})

    assert effects["build_types"] == ["Release", "Debug"]


def test_ci_build_types_returns_a_fresh_list():
    """Callers get a list of their own, not the module default."""
    assert _effects({})["build_types"] is not DEFAULT_CI_BUILD_TYPES
    assert isinstance(DEFAULT_CI_BUILD_TYPES, tuple), "the default must not be mutable"


@pytest.mark.parametrize("build_filter,matrix,expected", [
    # Every plain-library configuration is a non-testing one, so a release
    # keeps both legs.
    pytest.param({}, None, ["Release", "Debug"], id="library-configurations"),
    # wheel_only's Debug half is the Debug testing build alone.
    pytest.param({}, {"wheel_only": True}, ["Release"], id="wheel-only"),
    pytest.param({}, {"wheel_only": True, "pybind_build_types": ["Release", "Debug"]},
                 ["Release", "Debug"], id="wheel-only-debug-wheel"),
    # Intersected, not overwritten: a filter keeping only testing builds
    # leaves a release nothing on either leg.
    pytest.param({"options": {"testing": True}}, None, [], id="testing-required"),
])
def test_ci_release_build_types_keep_what_a_release_still_builds(build_filter, matrix, expected):
    """A tag's legs are the build types left a configuration once testing is dropped.

    Measured rather than assumed to be Release: whether a leg survives the
    release rule depends on what ``[matrix]`` builds on it.
    """
    assert _effects(build_filter, matrix)["release_build_types"] == expected


#: A wheel_only matrix offering both msvc runtimes, so a ``compiler.runtime``
#: pin can single Windows out: its pybind module is built for the dynamic
#: runtime alone, while Linux and macOS declare no runtime at all.
_BOTH_RUNTIMES = {"wheel_only": True, "compiler_runtime": ["dynamic", "static"]}

_STATIC_RUNTIME = {"compiler.runtime": "static"}

#: The same pin with the testing builds filtered out too, which leaves Windows
#: nothing on any leg rather than testing builds alone.
_STATIC_RUNTIME_NO_TESTING = dict(_STATIC_RUNTIME, options={"testing": False})

#: The GitHub CI_JOB_SETTINGS keys. "windows-vs2026" is the windows job's msvc 195
#: toolset, which the generator reports by toolset name (see the pin test below).
_GITHUB_JOBS = ["mac", "linux", "linux-arm", "windows", "windows-vs2026"]


@pytest.mark.parametrize("build_filter,matrix,expected", [
    # Nothing singles a platform out: every platform keeps the tag's only leg.
    pytest.param({}, {"wheel_only": True},
                 {"mac": ["Release"], "linux": ["Release"], "windows": ["Release"], "windows_vs2026": ["Release"]},
                 id="wheel-only"),
    # The case the union hides. Windows keeps the Release *testing* build and
    # nothing else, so a release leaves it nothing -- while mac and linux,
    # which declare no compiler.runtime, still build their wheels.
    pytest.param(_STATIC_RUNTIME, _BOTH_RUNTIMES,
                 {"mac": ["Release"], "linux": ["Release"], "windows": [], "windows_vs2026": []},
                 id="static-runtime-pin"),
    # A plain library builds every configuration on both legs.
    pytest.param({}, None,
                 {"mac": ["Release", "Debug"], "linux": ["Release", "Debug"],
                  "windows": ["Release", "Debug"], "windows_vs2026": ["Release", "Debug"]},
                 id="library-configurations"),
    # The split ignores an arch pin. Linux's reference row is x86_64 only, and
    # measured with the pin it would say linux-arm -- which reads that row and
    # really builds at armv8 -- keeps nothing. The jobs the pin does empty are
    # empty_ci_jobs' to report.
    pytest.param({"arch": "armv8"}, {"wheel_only": True},
                 {"mac": ["Release"], "linux": ["Release"], "windows": ["Release"], "windows_vs2026": ["Release"]},
                 id="arch-pin"),
])
def test_platform_release_build_types_split_the_tag_axis(build_filter, matrix, expected):
    """Per platform, the legs a release still builds -- the union cannot say it.

    ``release_build_types`` answers for the axis, which is rendered once and
    shared, so a leg one platform keeps is a leg all four jobs run. Whether a
    given job has anything to do there is this answer, not that one.
    """
    assert _effects(build_filter, matrix)["platform_release_build_types"] == expected


@pytest.mark.parametrize("build_filter,expected", [
    # Windows keeps its static-runtime testing builds on both legs; only a
    # release, which drops them, leaves it nothing.
    pytest.param(_STATIC_RUNTIME,
                 {"mac": ["Release", "Debug"], "linux": ["Release", "Debug"],
                  "windows": ["Release", "Debug"], "windows_vs2026": ["Release", "Debug"]},
                 id="testing-builds-kept"),
    # Without the testing builds there is nothing left on Windows at all, and
    # the Debug half of a wheel_only matrix is gone everywhere.
    pytest.param(_STATIC_RUNTIME_NO_TESTING,
                 {"mac": ["Release"], "linux": ["Release"], "windows": [], "windows_vs2026": []},
                 id="testing-builds-filtered"),
])
def test_platform_build_types_tell_an_empty_leg_from_a_testing_only_one(build_filter, expected):
    """Per platform, the legs that keep any configuration, testing ones included.

    Next to ``platform_release_build_types`` this is what separates a job only
    a release empties, which branch pipelines still pass, from one every
    pipeline fails.
    """
    assert _effects(build_filter, _BOTH_RUNTIMES)["platform_build_types"] == expected


@pytest.mark.parametrize("build_filter,matrix,expected", [
    # Nothing singles a platform out.
    pytest.param({}, {"wheel_only": True}, [], id="wheel-only"),
    # Windows keeps its testing builds, so only a release is empty there --
    # empty_release_legs' case, not this one.
    pytest.param(_STATIC_RUNTIME, _BOTH_RUNTIMES, [], id="testing-builds-kept"),
    pytest.param(_STATIC_RUNTIME_NO_TESTING, _BOTH_RUNTIMES, ["windows", "windows-vs2026"],
                 id="testing-builds-filtered"),
    # wheel_only's runtimes default to dynamic alone when configurations are
    # generated. load_build_filter refuses only the explicit
    # `compiler_runtime = ["dynamic"]` twin of this matrix, so this pin reaches
    # the measurement, which finds msvc nothing, testing builds included.
    pytest.param(_STATIC_RUNTIME, {"wheel_only": True}, ["windows", "windows-vs2026"],
                 id="wheel-only-default-runtimes"),
    # No wheel_only needed: a pybind-only filter meets the same dynamic-only
    # msvc module.
    pytest.param(dict(_STATIC_RUNTIME, options={"pybind": True}), None, ["windows", "windows-vs2026"],
                 id="pybind-only"),
    # Not the measured check's to report: the split ignores an arch pin, and
    # empty_ci_jobs names the jobs it empties from their fixed settings.
    pytest.param({"arch": "armv8"}, {"wheel_only": True}, [], id="arch-pin"),
])
def test_empty_platform_jobs_names_a_job_left_no_configuration(build_filter, matrix, expected):
    """A pin no job block fixes can still empty a job, which only the counts show.

    ``empty_ci_jobs`` compares the filter with each block's ``CI_JOB_SETTINGS``,
    and the Windows block builds both runtimes, so a ``compiler.runtime`` pin
    never trips it.
    """
    assert empty_platform_jobs(_effects(build_filter, matrix), _GITHUB_JOBS) == expected


def test_empty_release_legs_names_the_job_and_the_leg():
    """A tag leg only some platforms build is reported against the ones that don't."""
    effects = _effects(_STATIC_RUNTIME, _BOTH_RUNTIMES)

    assert empty_release_legs(effects, _GITHUB_JOBS) == [
        EmptyReleaseLeg("windows", "Release"),
        EmptyReleaseLeg("windows-vs2026", "Release"),
    ]


def test_empty_release_legs_is_quiet_when_every_platform_builds_the_leg():
    """The default wheel_only matrix leaves every job something to build on a tag."""
    effects = _effects({}, {"wheel_only": True})

    assert empty_release_legs(effects, _GITHUB_JOBS) == []


@pytest.mark.parametrize("build_filter,matrix,jobs", [
    # An os pin leaves every job but Windows no configuration at all.
    pytest.param({"os": "Windows"}, {"wheel_only": True}, ["mac", "linux", "linux-arm"],
                 id="os-pin"),
    # So does a static-runtime pin to Windows, once its testing builds go too.
    pytest.param(_STATIC_RUNTIME_NO_TESTING, _BOTH_RUNTIMES, ["windows", "windows-vs2026"],
                 id="static-runtime-no-testing"),
])
def test_empty_release_legs_leaves_a_job_with_nothing_to_the_empty_job_warning(
        build_filter, matrix, jobs):
    """A job with no configuration on any leg is reported once, as an empty job.

    Its branch pipelines fail too, on every leg, so naming its tag legs one by
    one -- as release-only failures -- would say less, and say it wrongly.
    """
    effects = _effects(build_filter, matrix)

    assert empty_platform_jobs(effects, _GITHUB_JOBS) == jobs
    assert empty_release_legs(effects, _GITHUB_JOBS) == []


def test_empty_release_legs_does_not_report_linux_arm_under_its_own_arch():
    """``arch = "armv8"`` keeps linux-arm whole, though Linux's reference row is x86_64.

    The x86_64 linux and windows jobs are the ones the pin empties, and
    empty_ci_jobs reports those. What is left -- mac and linux-arm -- both
    build the tag's leg.
    """
    build_filter = {"arch": "armv8"}
    effects = _effects(build_filter, {"wheel_only": True})

    assert empty_ci_jobs(build_filter, "github", _GITHUB_JOBS) == ["linux", "windows", "windows-vs2026"]
    assert empty_release_legs(effects, _GITHUB_JOBS) == []


@pytest.mark.parametrize("version, emptied", [
    pytest.param("194", "windows (Visual Studio 18)", id="vs2022-pin"),
    pytest.param("195", "windows (Visual Studio 17)", id="vs2026-pin"),
])
def test_a_compiler_version_pin_names_the_windows_toolset_it_empties(version, emptied):
    """Each Windows toolset is measured against its own matrix, not the msvc 194 one.

    The generator passes the windows job as one ``(name, key)`` pair per
    toolset, and both checks have to agree on them. Read against the
    ``windows`` row alone, a 195 pin would leave the measured split nothing
    there and name the msvc 195 legs -- the ones that still build -- as empty.
    """
    build_filter = {"compiler.version": version}
    toolsets = [("windows (Visual Studio 17)", "windows"),
                ("windows (Visual Studio 18)", "windows-vs2026")]

    assert empty_ci_jobs(build_filter, "github", toolsets) == [emptied]
    assert empty_platform_jobs(_effects(build_filter), toolsets) == [emptied]


def test_github_job_platforms_covers_every_job_block():
    """Every GitHub job block has a platform to read, or the lookup raises."""
    assert set(GITHUB_JOB_PLATFORMS) == set(CI_JOB_SETTINGS["github"])
    # linux-arm differs from linux by arch alone, and the split is measured
    # without an arch pin, so one answer serves the two jobs.
    assert GITHUB_JOB_PLATFORMS["linux-arm"] == GITHUB_JOB_PLATFORMS["linux"]


@pytest.mark.parametrize("build_filter,expected", [
    pytest.param({}, ["Release-testing", "Debug-testing"], id="no-filter"),
    pytest.param({"build_type": "Release"}, ["Release-testing"], id="pinned-release"),
    pytest.param({"build_type": "Debug"}, ["Debug-testing"], id="pinned-debug"),
    pytest.param({"options": {"testing": True}},
                 ["Release-testing", "Debug-testing"], id="testing-required"),
    # The axis build_types cannot answer: Release survives on its pybind
    # configurations, but none of them stages a test runner.
    pytest.param({"options": {"pybind": True}}, [], id="pybind-only-stages-no-runner"),
    pytest.param({"options": {"testing": False}}, [], id="testing-excluded"),
])
def test_ci_test_labels_name_the_staged_testing_configurations(build_filter, expected):
    """The generated test jobs come from the runners the build really stages.

    Deriving them from ``build_types`` instead would emit a job for a build type
    that survives on its pybind or plain-library configurations alone, and that
    job would fail looking for a ``*-testing`` directory nothing wrote.
    """
    assert _effects(build_filter)["test_labels"] == expected


def test_ci_test_labels_are_linux_only():
    """Windows compiles and tests in one job, so its configurations add no labels.

    Without the platform restriction the msvc matrix would contribute
    ``Release-dynamic-testing`` and friends, and Linux test jobs would be
    generated for artifact directories no Linux build stages.
    """
    labels = _effects({})["test_labels"]

    assert labels == ["Release-testing", "Debug-testing"]
    assert not [label for label in labels if "dynamic" in label or "static" in label]


@pytest.mark.parametrize("build_filter,expected", [
    pytest.param({}, {"mac": True, "linux": True, "windows": True, "windows_vs2026": True}, id="no-filter"),
    pytest.param({"options": {"pybind": True}},
                 {"mac": True, "linux": True, "windows": True, "windows_vs2026": True}, id="pybind-required"),
    pytest.param({"options": {"pybind": False}},
                 {"mac": False, "linux": False, "windows": False, "windows_vs2026": False}, id="pybind-excluded"),
    # Each of these empties the pybind subset without naming pybind at all.
    pytest.param({"build_type": "Debug"},
                 {"mac": False, "linux": False, "windows": False, "windows_vs2026": False}, id="debug-has-no-pybind"),
    pytest.param({"options": {"testing": True}},
                 {"mac": False, "linux": False, "windows": False, "windows_vs2026": False},
                 id="testing-is-disjoint-from-pybind"),
    # Windows-only: msvc pybind variants are produced for the dynamic runtime
    # only, while Linux and macOS declare no compiler.runtime to match against.
    pytest.param({"compiler.runtime": "static"},
                 {"mac": True, "linux": True, "windows": False, "windows_vs2026": False}, id="static-runtime-windows-only"),
])
def test_wheel_steps_follow_the_surviving_pybind_count(build_filter, expected):
    """Wheel steps come out per platform, on survivors rather than on the pin.

    Asking only whether `pybind` was pinned False kept the wheel steps for
    filters that build no wheel: on GitLab `build.py` exits 1 when --wheel-dir
    extracts nothing, and on GitHub the Release-gated steps publish a release
    with no wheel in it and stay green.
    """
    assert _effects(build_filter)["wheel_enabled"] == expected


def test_wheel_steps_survive_where_the_matrix_restores_pybind():
    """A Debug pin is fine when [matrix] builds Debug modules."""
    effects = _effects({"build_type": "Debug"},
                       matrix={"pybind_build_types": ["Release", "Debug"]})

    assert effects["wheel_enabled"] == {"mac": True, "linux": True, "windows": True, "windows_vs2026": True}


# --- empty_ci_jobs ---


def test_empty_ci_jobs_none_for_build_type_only_filter():
    """build_type is a matrix axis, so pinning it empties no job."""
    jobs = ["mac", "linux", "windows"]
    assert empty_ci_jobs({"build_type": "Release"}, "github", jobs) == []


def test_empty_ci_jobs_flags_platform_pins():
    """An os pin leaves every non-matching job block with nothing to build."""
    jobs = ["mac", "linux", "linux-arm", "windows"]
    assert empty_ci_jobs({"os": "Windows"}, "github", jobs) == ["mac", "linux", "linux-arm"]


def test_empty_ci_jobs_flags_arch_and_compiler_pins():
    """The arch and compiler settings are fixed per job block too."""
    jobs = ["mac", "linux", "linux-arm", "windows"]
    assert empty_ci_jobs({"arch": "armv8"}, "github", jobs) == ["linux", "windows"]
    assert empty_ci_jobs({"compiler": "gcc"}, "github", jobs) == ["mac", "windows"]


def test_empty_ci_jobs_only_considers_emitted_jobs():
    """A job the [ci] toggles left out isn't reported as empty."""
    assert empty_ci_jobs({"os": "Windows"}, "github", ["windows"]) == []


def test_empty_ci_jobs_handles_gitlab_job_names():
    """The GitLab build jobs are named differently from GitHub's blocks."""
    jobs = ["Conan Build", "Conan Build - Windows"]
    assert empty_ci_jobs({"os": "Windows"}, "gitlab", jobs) == ["Conan Build"]


# --- coverage_conflicts ---


def test_coverage_conflicts_empty_for_compatible_filter():
    """A filter that leaves both coverage builds alone reports nothing."""
    assert coverage_conflicts({"compiler.runtime": "dynamic"}, "3.13") == []


def test_coverage_conflicts_empty_when_build_type_unpinned():
    """Leaving build_type open is the only way both coverage builds survive."""
    assert coverage_conflicts({}, "3.13") == []


@pytest.mark.parametrize("pinned,cancelled,survives", [
    pytest.param("Debug", "Python", "Release", id="debug-pin-cancels-python"),
    pytest.param("Release", "C++", "Debug", id="release-pin-cancels-cpp"),
])
def test_coverage_conflicts_flags_any_build_type_pin(pinned, cancelled, survives):
    """The two coverage builds pin different types, so any pin cancels exactly one.

    The C++ report comes from a Debug build and the Python report from a Release
    one, so there is no build_type a filter can pin that leaves both alive.
    """
    conflicts = coverage_conflicts({"build_type": pinned}, "3.13")
    assert len(conflicts) == 1
    assert f'build_type = "{pinned}"' in conflicts[0]
    assert f"{cancelled} coverage build" in conflicts[0]
    assert f"pins {survives}" in conflicts[0]


@pytest.mark.parametrize("option,value,report", [
    pytest.param("testing", False, "C++", id="testing-excluded"),
    pytest.param("pybind", False, "Python", id="pybind-excluded"),
    pytest.param("testing", True, "Python", id="testing-required"),
    pytest.param("pybind", True, "C++", id="pybind-required"),
])
def test_coverage_conflicts_flags_both_directions(option, value, report):
    """The two coverage builds pin inverse options, so requiring one cancels the other.

    ``pybind = true`` is as fatal to the C++ coverage build as ``pybind = false``
    is to the Python one — the ``is False``-only check missed that half.
    """
    conflicts = coverage_conflicts({"options": {option: value}}, "3.13")
    assert len(conflicts) == 1
    assert report in conflicts[0]
    assert f"options.{option}" in conflicts[0]


def test_coverage_conflicts_flags_mismatched_python_version():
    """The Python coverage build pins one ABI; a filter pinning another cancels it."""
    conflicts = coverage_conflicts({"options": {"python_version": "3.10"}}, "3.13")
    assert len(conflicts) == 1
    assert "python_version" in conflicts[0]


def test_coverage_conflicts_accepts_matching_python_version():
    """Pinning the ABI coverage already uses is not a conflict."""
    assert coverage_conflicts({"options": {"python_version": "3.13"}}, "3.13") == []


def test_coverage_conflicts_skips_python_version_when_unresolved():
    """Callers without a resolved coverage ABI don't get a bogus conflict."""
    assert coverage_conflicts({"options": {"python_version": "3.10"}}, None) == []


# --- ci_build_jobs: names and instrumentation ---


def _wheel_only_jobs(**matrix):
    """The GitLab build jobs a wheel_only coverage pipeline would emit.

    Coverage is on and the ABI pinned, because that is the shape the two axes
    under test only exist in: without coverage nothing is instrumented, and
    without a pinned ABI there is no "the build type the coverage run reads".
    """
    config = BuildToml(library_name="xmscore",
                       matrix=_matrix(wheel_only=True, **matrix))
    return ci_build_jobs({}, config, ["3.13"], coverage=True,
                         coverage_python_version="3.13")


def test_pybind_job_names_omit_the_build_type_when_the_matrix_has_one():
    """One pybind build type needs no prefix, and must not grow one.

    These names are `needs:` targets in the generated pipeline, so a prefix
    added for an axis the matrix does not span is churn in every consumer of
    the name in exchange for no disambiguation.
    """
    names = [job["name"] for job in _wheel_only_jobs()]
    assert "Python Instrumented Build" in names
    assert "Python Build" in names


def test_pybind_job_names_carry_the_build_type_when_the_matrix_spans_two():
    """[matrix].pybind_build_types = two build types puts both in the names."""
    names = [job["name"] for job
             in _wheel_only_jobs(pybind_build_types=["Release", "Debug"])]
    assert "Release Python Instrumented Build - py3.13" in names
    assert "Debug Python Build - py3.13" in names


@pytest.mark.parametrize("matrix, versions", [
    ({}, ["3.13"]),
    ({"pybind_build_types": ["Release", "Debug"]}, ["3.13"]),
    ({}, ["3.13", "3.14"]),
    ({"pybind_build_types": ["Release", "Debug"]}, ["3.13", "3.14"]),
    ({"compiler_runtime": ["dynamic", "static"]}, ["3.13"]),
])
def test_build_job_names_are_unique(matrix, versions):
    """No two jobs share a name, across every axis the fan-out can span.

    A GitLab job name is a YAML mapping key. Two jobs sharing one is not an
    error the pipeline reports -- the later block replaces the earlier, that
    configuration is never built, and the deploy then restores an export
    tarball no job wrote, because the tarball is named for the config *label*
    which does carry the build type.
    """
    config = BuildToml(library_name="xmscore",
                       matrix=_matrix(wheel_only=True, **matrix))
    jobs = ci_build_jobs({}, config, versions, coverage=True,
                         coverage_python_version=versions[0])
    names = [job["name"] for job in jobs]
    assert len(names) == len(set(names)), sorted(names)


def test_name_build_jobs_raises_when_two_jobs_would_share_a_name():
    """A naming axis the function does not know about stops generation.

    Two testing jobs at one build type stand in for whatever axis is added
    next -- a compiler_runtime fan-out, a second toolchain. The point is that
    it fails here rather than rendering a pipeline that quietly builds less
    than the matrix asked for.
    """
    jobs = [
        {"kind": "testing", "build_type": "Debug", "instrumented": False,
         "python_version": "3.13", "tag_policy": "except"},
        {"kind": "testing", "build_type": "Debug", "instrumented": False,
         "python_version": "3.13", "tag_policy": "except"},
    ]
    with pytest.raises(ValueError, match=r"same name.*'Debug Build'"):
        _name_build_jobs(jobs)


def test_only_the_pybind_build_type_the_coverage_run_reads_is_instrumented():
    """A second pybind build type builds clean, not instrumented.

    The Python coverage leg's filter pins one build type, so a Debug pybind
    job would compile an instrumented module `--leg python` never reads -- and
    write coverage-status-python.json and cov-cpp-tracefile-python.json over
    the leg that is read, since both files are named for the leg and neither
    for the build type.
    """
    jobs = _wheel_only_jobs(pybind_build_types=["Release", "Debug"])
    instrumented = {(job["kind"], job["build_type"])
                    for job in jobs if job["instrumented"]}
    assert ("pybind", "Release") in instrumented
    assert ("pybind", "Debug") not in instrumented


def test_the_instrumented_pybind_job_is_the_one_the_python_leg_builds():
    """The CI planner and the coverage run agree on the measured build type.

    Asserted against the constant the coverage leg's filter is built from
    rather than a literal, so the two cannot be changed apart.
    """
    jobs = _wheel_only_jobs(pybind_build_types=["Release", "Debug"])
    measured = [job for job in jobs
                if job["kind"] == "pybind" and job["instrumented"]]
    assert [job["build_type"] for job in measured] == [COVERAGE_PYBIND_BUILD_TYPE]
    assert [job["coverage_leg"] for job in measured] == ["python"]


# --- ci_build_jobs: platforms ---


def _mac_jobs(build_filter=None, build_types=None, **matrix):
    """The macOS build jobs ``generate_ci`` would plan for this matrix."""
    config = BuildToml(library_name="xmscore", matrix=_matrix(**matrix))
    return ci_build_jobs(build_filter or {}, config, ["3.13"], platform="mac",
                         build_types=build_types)


@pytest.mark.parametrize("matrix", [{}, {"wheel_only": True}])
def test_mac_job_names_are_the_linux_names_with_a_platform_suffix(matrix):
    """The macOS jobs reuse Linux's naming and only append the platform.

    The two sets share one pipeline, and a GitLab job name is a mapping key,
    so a macOS job named like its Linux twin would replace it silently.
    """
    config = BuildToml(library_name="xmscore", matrix=_matrix(**matrix))
    linux = [job["name"] for job in ci_build_jobs({}, config, ["3.13"])]
    mac = [job["name"] for job in ci_build_jobs({}, config, ["3.13"], platform="mac")]
    assert mac == [f"{name} - macOS" for name in linux]


def test_mac_jobs_span_the_whole_matrix_by_default():
    """Without wheel_only, macOS builds both Library builds, Python and both test builds.

    The Library builds stay because a Conan consumer on a Mac resolves them
    and nothing else publishes them; one job each keeps every VM's disk to one
    configuration.
    """
    assert {(job["kind"], job["build_type"]) for job in _mac_jobs()} == {
        ("library", "Release"), ("library", "Debug"), ("pybind", "Release"),
        ("testing", "Release"), ("testing", "Debug"),
    }


def test_a_release_restriction_leaves_wheel_only_macos_its_two_release_jobs():
    """wheel_only macOS: Release tests on branches, the Release wheel always.

    The tag policy is the half that matters on a tag: only the Python build
    may run there, since it is the job whose wheel is delocated and published.
    """
    jobs = _mac_jobs(build_types=("Release",), wheel_only=True)
    assert {(job["name"], job["build_type"], job["tag_policy"]) for job in jobs} == {
        ("Release Build - macOS", "Release", "except"),
        ("Python Build - macOS", "Release", "always"),
    }


def test_a_debug_pin_under_a_release_restriction_leaves_no_macos_job():
    """A filter and the Release restriction that cancel out plan nothing.

    Empty rather than an error: generate_ci warns about it and renders the
    rest of the pipeline.
    """
    assert _mac_jobs({"build_type": "Debug"}, build_types=("Release",), wheel_only=True) == []
