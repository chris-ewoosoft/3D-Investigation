# Qt contracts by topic

Locate a topic with `rg -n '^## ' Docs/agents/cpp.md`. For matching tests and
guard requirements see [C++ checks](cpp-checks.md).

## ABI and linking

- Keep one AppCore.dll (kernel, utils, services). The exe owns the app shell.
  Plugins and tests link AppCore. Deploy it with the exe, Qt plugins and translations.
- Public headers live in `src/include/` and `src/utils/`. Keep concrete
  `src/core/` private even on include paths. Keep heavy SDKs private and
  heavy helpers in services. Plugins including VTK/OpenCV/PCL declare their
  own dependencies and use SharedPCH. Others use SharedPCHLight.
- Preserve both IPlugin checks, apiVersion and kAbiFingerprint (toolchain,
  SDK versions and transitive header contents including angle includes).
  Regenerate InterfaceAbiHash.h via CMake. Check TestArchitectureBoundaries,
  TestInterfaceAbi and TestInterfaceAbiIncremental.

## Plugin lifecycle

- PluginDependencyResolver orders hard dependencies before phase hints
  (kernel, platform, default, ui, late), loadOrder and discovery order.
  Fail before initialization on missing dependencies, duplicates, unknown
  phases or cycles. Keep ordering out of plugins.
- PluginHost owns discovery through shutdown. Contain exceptions from every
  metadata virtual, initialization and cleanup. Use safePluginName even for
  diagnostics. Drop all on resolution failure. Roll back through the failing
  plugin on init failure. Clean up in reverse order.
- The shell survives teardown. Synchronously remove every installed object
  including docks via IShellService::deleteDockWidget, AbstractRibbonPanel
  groups, menu widgets and event filters. Avoid deleteLater and invalid dock
  casts. Unload releases the root even when Qt keeps the DLL mapped.
  Check releasedPluginCount, TestPluginDependencyResolver, TestPluginHost
  and TestPluginSmoke (must install UI and leave none behind).

## Registry and UI

- Resolve narrow interfaces via `ctx->services()->get<T>()`. The registry is
  const for consumers. Only the composition root writes via MutableServiceRegistry.
  No const casts, concrete singletons or top-level window searches.
- AppShell owns UserManager and LanguageManager. Limit AppConfig::bootstrap()
  to Main and AppShell. Elsewhere inject IAppPaths. Pass dependencies into
  dialog constructors. Use IShellService, IProgressDialog, ILanguageService
  or IAppContext::translate() and stable AppConstants::TabIds for routing.
- Export QObject interfaces with APP_EXPORT. Declare signals there and
  inherit QObject only through that interface. Keep plain services plain.
  Limit VTK exposure to ISceneService actor/renderer plumbing. Use its
  resetCamera and showImage methods to keep viewer UI light.

## Threads and shutdown

- Run blocking mail and GUI-triggered inference via `blocking::run(callable,
  &tracker)` on a dedicated QThread. QtConcurrent can run inline. Keep
  mail::enforceBackgroundThread. Join tracked work with bounded waits before
  releasing services or widgets. Give every waitForFinished an explicit timeout.
- Finish QPromise explicitly to avoid cancelled results. Release the tracker
  even on failure. Contain and log exceptions inside the worker. Return
  domain errors as data so result() cannot rethrow in a slot.
- GuardedApplication::notify protects GUI dispatch (TestGuardedApplication).
  Guard thread entry points separately. VideoTrackerThread::run must report
  errorOccurred and finishedTracking on failure.

## AI loading and inference

- Use the [thread rules](#threads-and-shutdown). AppCore's AIModelLoadService
  owns async loading and cancellation. Plugins use IAIModelLoadService and
  readiness queries. Synchronous loaders stay on private IAIModelAdmin.
- AIProcessorPlugin dispatches one inference at a time via dispatchInference,
  applies the QFutureWatcher result and joins before cleanup. Direct GUI calls
  can bypass the architecture guard. Keep a guard per raw AIService call via
  ai::runInferenceGuarded or ai::runDetectionGuarded and preserve load barriers.
  Check TestAIModelLoadService, TestAIService and TestPluginUi.

## Reconstruction

The worker holds m_mutex for the run. UI queries read only published state
under m_publishedMutex including point count. Mutators refuse contention via
try_to_lock. Publish the final snapshot and count on success and cancellation.
Always lock m_mutex before m_publishedMutex. Exercise all sibling methods
under contention in TestReconstructionService.

## Users and secrets

- One UserManager implements IAuthService, IUserProfileService, IUserAdminService,
  ISmtpCredentialService, IUserPreferences and ILicenseService. Resolve only
  required capabilities. Reserve IUserManager for aggregate needs.
  Share values via UserTypes.h. Credentials stay in UserAccountStore, outside
  UserInfo and profile updates.
- Consume verified OTP proof once per reset and apply the change-password policy.
  Preserve CryptoUtils' OpenSSL PBKDF2-HMAC-SHA256 format, iteration cap
  kMaxPbkdf2Iterations and constant-time comparison.
- UserSettingsStore::secretKeys routes secrets through the vault even via
  preference setters. Retire plaintext after successful migration.
  Keep LicenseKeyLedger's hashed path buckets and DPAPI `enc1:` migration.
  On backend failure return empty and preserve the prior value. Only platforms
  without a backend may use `plain:`. Exercise setProtectionFailureForTesting,
  TestSecretProtection, TestUserManagerCrypto and TestUserAuthDialogs.

## Desktop actions and chat

- Each action in `Config/agent_action_manifest.json` has exactly one plugin
  owner (TestAgentActionsContract). Use sample_data and applySampleDefaults
  before agentUiActionRequested. Handlers consume supplied path/folder.
- ChatSessionManager owns selection and attachment/thumbnail cleanup.
  ChatSessionStore takes user and config path. Preserve ChatMessage JSON,
  ChatRole and path lists. Filter with isModelRole() to keep UI traces off
  the wire (HTTP 422). Check TestChatSessionManager.
- AIAssistant orchestrates requests. Keep pending work in AIRequestQueue
  and process readiness in AIServerProcessController. Inject the network
  manager and use markServerReady() in TestAIAssistant. Check TestAIRequestQueue
  and TestAIServerProcessController for queue and process changes.
