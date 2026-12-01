"""Shared constants for the xmsconan tools.

Everything here names a Conan remote, a compiler identity, or a Python
version set that more than one module needs.  They live in one place so a remote rename or a toolchain
bump is a single edit rather than a grep-and-hope across the package.

Note: :mod:`xmsconan.xms_conan2_file` deliberately does **not** import from
this module.  ``build_file_generator.copy_xms_conan2_file()`` copies that file
next to each library's generated ``conanfile.py``, where it is imported as a
top-level ``xms_conan2_file`` module with no ``xmsconan`` package around it,
so it has to stay standalone and repeat the msvc 192 literal.
"""
import re

#: Python versions the conanfile's ``python_version`` option accepts.
#:
#: This repeats the literal in :mod:`xmsconan.xms_conan2_file` for the reason
#: given above -- that module cannot import from here -- so
#: ``test_supported_python_versions_matches_the_recipe`` pins the two together.
#: A version that passes CI generation but is missing from the recipe option
#: produces a matrix leg that dies at conan configure time.
SUPPORTED_PYTHON_VERSIONS = ("3.10", "3.13", "3.14")


#: Accepted values of ``build.toml``'s ``testing_framework``.
#:
#: Repeats ``XmsConan2File.TESTING_FRAMEWORKS`` for the standalone-copy reason
#: above; ``test_vocabularies_match_the_recipe`` pins the two together. A value
#: outside this set used to add no test framework at all and surface as a CMake
#: "cannot find cxxtest" much later.
TESTING_FRAMEWORKS = ("cxxtest", "gtest")

#: Accepted values of ``build.toml``'s ``python_binding_type``.
#:
#: Repeats ``XmsConan2File.PYTHON_BINDING_TYPES``, pinned by the same test. A
#: value outside this set was silent end to end and shipped a Python package
#: with no native module in it.
PYTHON_BINDING_TYPES = ("pybind11", "vtk_wrap")


def version_sort_key(version) -> tuple:
    """Sort a ``"3.10"``-style version string numerically, not lexically.

    ``"3.9" > "3.10"`` under string comparison, which would pick the wrong
    "highest" entry the moment a two-digit minor is in play.
    """
    return tuple(int(part) for part in str(version).split("."))


#: Base URL of the Aquaveo Artifactory Conan 2 repositories.  Every remote
#: URL below is this plus the repository name.
ARTIFACTORY_BASE_URL = "https://conan2.aquaveo.com/artifactory/api/conan"

#: Conan remote name for the CI-published packages (msvc 194 and 195, gcc, clang).
DEFAULT_REMOTE_NAME = "aquaveo"

#: Artifactory URL backing :data:`DEFAULT_REMOTE_NAME` (the
#: ``aquaveo-stable`` repository).
DEFAULT_REMOTE_URL = f"{ARTIFACTORY_BASE_URL}/aquaveo-stable"

#: Conan remote name for the Visual Studio 2019 (msvc 192) packages, built
#: either on a developer workstation or by the GitLab jobs a repository opts
#: into with ``[ci].windows_vs2019``.  Kept separate from
#: :data:`DEFAULT_REMOTE_NAME` so the legacy binaries never mix with the
#: msvc 194 ones.
VS2019_REMOTE_NAME = "aquaveo-vs2019"

#: Artifactory URL backing :data:`VS2019_REMOTE_NAME`.
VS2019_REMOTE_URL = f"{ARTIFACTORY_BASE_URL}/aquaveo-vs2019"

#: Conan ``compiler.version`` value identifying the Visual Studio 2019
#: toolset.  Packages with this compiler version are published to
#: :data:`VS2019_REMOTE_NAME` rather than to :data:`DEFAULT_REMOTE_NAME`.
MSVC_VS2019_VERSION = "192"

#: Key into :data:`xmsconan.package_tools.matrix.configurations` selecting
#: the msvc 192 matrix.
#:
#: Named here rather than in one of its callers because there are now two:
#: :mod:`xmsconan.build_tools.vs2019_build`, which drives the workstation
#: build, and the GitLab generator, which writes the key into the generated
#: pipeline's ``build.py --platform`` invocation.  A literal in each would be
#: free to drift, and the failure mode is quiet -- an unknown key raises, but
#: a *stale* one would build the wrong matrix and publish it as msvc 192.
VS2019_PLATFORM_KEY = "windows_vs2019"


#: Conan ``compiler.version`` value identifying the Visual Studio 2026 (v145)
#: toolset.  Unlike msvc 192, these packages share :data:`DEFAULT_REMOTE_NAME`
#: with the msvc 194 ones: both toolchains resolve the same third-party stack
#: (boost 1.86, zlib 1.3.1), and Conan's package ids already keep the two
#: compiler versions apart on one remote.
MSVC_VS2026_VERSION = "195"

#: Key into :data:`xmsconan.package_tools.matrix.configurations` selecting
#: the msvc 195 matrix -- built by the Visual Studio 18 legs of the GitHub
#: workflow's ``windows`` job, beside its msvc 194 legs rather than instead
#: of them.
VS2026_PLATFORM_KEY = "windows_vs2026"

#: The Windows matrices that are a *second* toolchain beside
#: :data:`WINDOWS_PLATFORM_KEY`.  They publish Conan packages but no wheel: a
#: wheel's tags (``cp313-cp313-win_amd64``) say nothing about which MSVC built
#: it, so a second toolchain's wheel is the same filename on the index as the
#: msvc 194 one and the two would overwrite each other by upload order.
SECONDARY_WINDOWS_PLATFORM_KEYS = (VS2019_PLATFORM_KEY, VS2026_PLATFORM_KEY)


#: Key into :data:`xmsconan.package_tools.matrix.configurations` selecting
#: the msvc 194 matrix -- the one every Windows build except the msvc 192 and
#: msvc 195 legs builds and publishes.
#:
#: Beside its siblings above rather than in its one reader
#: (:mod:`xmsconan.job_tools.deploy`): the three Windows keys name the parts
#: of one decision, and a reader who finds one of them here should not have
#: to learn that the others live somewhere else.
WINDOWS_PLATFORM_KEY = "windows"


#: Build-folder suffix for each CMake generator.  CMake refuses to reuse a
#: binary directory configured by a different generator, so a Ninja build and a
#: Visual Studio build of the same recipe need separate folders.
#:
#: :mod:`xmsconan.xms_conan2_file` repeats this mapping for the same reason it
#: repeats the msvc 192 literal (see the module note above): it is copied next
#: to each generated ``conanfile.py`` and must stay standalone.  The two copies
#: are pinned together by ``test_generator_folder_suffixes_match_recipe``.
GENERATOR_FOLDER_SUFFIXES = {
    "ninja multi-config": "ninja",
    "ninja": "ninja",
    "xcode": "xcode",
    "unix makefiles": "make",
}

#: Generators that build several configurations from one configure step.  These
#: collapse Debug/Release into build presets rather than separate configure
#: presets.
MULTI_CONFIG_GENERATOR_MARKERS = ("multi-config", "visual studio", "xcode")


def build_folder_for_generator(generator, kind, discriminators):
    """Return the build folder name for ``generator``, build ``kind`` and settings.

    Three axes, all of which must separate folders:

    * generator -- CMake refuses to reuse a binary directory configured by a
      different generator.
    * kind (``testing`` / ``python`` / ``library``) -- each installs a different
      Conan dependency set (gtest, pybind11, neither), so sharing a folder means
      the second install overwrites the first one's generated toolchain.
    * discriminators -- the remaining package-id axes that vary *within* one
      platform matrix: python version, ``wchar_t`` and MSVC runtime. The Windows
      matrix fans out over runtime and ``wchar_t``, so without these four library
      configurations and two testing configurations collapse onto one folder.
      They configure with the same generator, so CMake does not object the way it
      does on a generator mismatch: the second install silently overwrites the
      first one's toolchain and the build links against the wrong runtime.

    ``compiler.version`` is deliberately not among them, though it is part of the
    package id. Every matrix in ``matrix.configurations`` pins exactly
    one, so it never separates two configurations in the same generated
    CMakePresets.json; the only exposure is building ``windows`` (msvc 194) and
    ``windows_vs2019`` (msvc 192) or ``windows_vs2026`` (msvc 195) from one
    clone, and covering that would put the compiler version into every preset
    name on every platform.

    All three arguments are required. ``discriminators`` defaulting to empty would
    be exactly the behavior that let a whole Windows matrix share one folder, and
    a caller that omits it gets no other signal.

    An unset generator keeps the historical ``build`` folder, which is what the
    ephemeral profile used by ``build.py`` produces.
    """
    if not generator:
        return "build"
    if isinstance(discriminators, str):
        # `*discriminators` would splat it per character into
        # `build_library_ninja_s_t_a_t_i_c` rather than raising.
        raise TypeError("discriminators must be a sequence of strings, not a bare str")
    key = str(generator).strip().lower()
    suffix = GENERATOR_FOLDER_SUFFIXES.get(key)
    if suffix is None:
        suffix = "vs" if key.startswith("visual studio") else re.sub(r"[^a-z0-9]+", "-", key).strip("-")
    # Slug the discriminators the same way the generator suffix is slugged above.
    # Every value reaching here today is already path-safe -- fixed matrix enums
    # plus a python version matched by `matrix.PYTHON_VERSION_RE` -- but this is the one
    # place that can hold that true for the next axis someone adds.
    parts = [str(part) for part in discriminators if part]
    parts = [re.sub(r"[^A-Za-z0-9]+", "-", part).strip("-") for part in parts]
    # Underscore, not hyphen: every xms repo already ignores `build_*/`, so the
    # generated folders are covered without touching ten .gitignore files.
    parts = ["build", kind, suffix, *parts]
    return "_".join(str(part) for part in parts if part) or "build"


def is_multi_config_generator(generator):
    """Whether ``generator`` configures several build types at once."""
    key = str(generator or "").strip().lower()
    return any(marker in key for marker in MULTI_CONFIG_GENERATOR_MARKERS)
