"""Application-level constants for CodeBoarding."""

DART_LANGUAGE_KEY = "dart"
FLUTTER_SDK_KEY = "flutter"

CODEBOARDING_DIR_NAME = ".codeboarding"
ANALYSIS_FILENAME = "analysis.json"
FINGERPRINT_FILENAME = "fingerprint.json"
STATIC_ANALYSIS_PKL = "static_analysis.pkl"
STATIC_ANALYSIS_SHA = "static_analysis.sha"
CODEBOARDING_VERSION_FILENAME = "codeboarding_version.json"
PERSISTED_ANALYSIS_ARTIFACT_FILENAMES = (
    ANALYSIS_FILENAME,
    FINGERPRINT_FILENAME,
    STATIC_ANALYSIS_PKL,
    STATIC_ANALYSIS_SHA,
    CODEBOARDING_VERSION_FILENAME,
)
# Ignore-file names read from a repo (``.gitignore`` at the repo root,
# ``.codeboardingignore`` under ``CODEBOARDING_DIR_NAME``).
GITIGNORE_FILENAME = ".gitignore"
CODEBOARDINGIGNORE_FILENAME = ".codeboardingignore"
DEFAULT_STATIC_RELATION_LABEL = "calls"
# Document names the renderers give the root analysis; no expanded component may take one.
DEFAULT_ROOT_DOCUMENT_NAME = "overview"
CLI_ROOT_DOCUMENT_NAME = "on_boarding"
ROOT_DOCUMENT_NAMES = (DEFAULT_ROOT_DOCUMENT_NAME, CLI_ROOT_DOCUMENT_NAME)


# Minimum number of clusters needed for meaningful component decomposition.
# If a subgraph has fewer clusters than this threshold, we expand to method-level
