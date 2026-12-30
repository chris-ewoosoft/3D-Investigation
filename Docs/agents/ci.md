# GitHub Actions checks

- Identify the workflow, event, runner and first failing step. Inspect a short
  log excerpt. Separate cancellation, timeout, provisioning, configuration,
  build and test failures. Only follow a failing command into its owner.
- For trigger changes compare old and new behavior on one included and one
  excluded path plus manual dispatch where supported. Preserve existing
  branch, tag, path and workflow_dispatch behavior outside the request.
- Keep finite job timeouts. Avoid cancelling long dependency bootstraps.
  Preserve pinned toolchains, caches and platform coverage. Never hide a
  failing gate with continue-on-error or a later successful shell command.
- In both Build-C++-ci.yml and Build-Release-Ver-ci.yml keep the ONNXRUNTIME_DIR
  provision/cache steps and pass FETCHCONTENT_SOURCE_DIR_ONNXRUNTIME to
  Configure. Keep the CI vcpkg Qt selection and libaec overlay.
- Validate edited YAML and expressions with actionlint when available.
  Reproduce the affected step locally where feasible. Report which cases
  ran locally and which still need a hosted runner. Avoid triggering releases
  or publishing artifacts during verification.
