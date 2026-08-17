# Jenkins CI Failure Scan — Open PRs

- Repository: CenturyLinkFederal/EIS-Unified-Test-Automation
- Scanned at (UTC): 2026-07-10 14:53:38Z
- Open PRs with CI failures: **1**

---

## PR #498: [TEST2: TEST_PSEIS-96180] Feature coverage for Deliver Files
- **Author:** SindhuGadeela
- **Branch:** `master`
- **GitHub:** https://github.com/CenturyLinkFederal/EIS-Unified-Test-Automation/pull/498
- **Failed checks:** 1

### Failed Check 1: `check-version`
- Conclusion : `failure`
- Build URL  : https://jenkinsprod.corp.intranet:8443/job/FEDERAL/job/EIS-Testing/job/EIS_Unified_Pipeline/job/Test_Development/job/EIS-Unified-Test-Script-Review/job/PR-498/lastBuild
- Browser    : [https://jenkinsprod.corp.intranet:8443/login?from=%2Fjob%2FFEDERAL%2Fjob%2FEIS-Testing%2Fjob%2FEIS_Unified_Pipeline%2Fjob%2FTest_Development%2Fjob%2FEIS-Unified-Test-Script-Review%2Fjob%2FPR-498%2FlastBuild%2Fdisplay%2Fredirect](https://jenkinsprod.corp.intranet:8443/login?from=%2Fjob%2FFEDERAL%2Fjob%2FEIS-Testing%2Fjob%2FEIS_Unified_Pipeline%2Fjob%2FTest_Development%2Fjob%2FEIS-Unified-Test-Script-Review%2Fjob%2FPR-498%2FlastBuild%2Fdisplay%2Fredirect)
- Hits found : 10

#### Hit 1 — `GENERAL_ERROR` at console line **341**

> **Failing line:** `[2026-07-07T16:51:16.837Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-releases/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_test has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)`

```text
  [   338]  [2026-07-07T16:51:16.837Z] [WARNING] Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
  [   339]  [2026-07-07T16:51:16.837Z] [WARNING] Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)
  [   340]  [2026-07-07T16:51:16.837Z] [WARNING] Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_3rdparty (https://nexusprod.corp.intranet:8443/repository/3rdParty/): status code: 401, reason phrase: Unauthorized (401)
  [   341]  [2026-07-07T16:51:16.837Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-releases/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_test has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
  [   342]  [2026-07-07T16:51:16.837Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-public/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_public has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)
  [   343]  [2026-07-07T16:51:16.837Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/3rdParty/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_3rdparty has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_3rdparty (https://nexusprod.corp.intranet:8443/repository/3rdParty/): status code: 401, reason phrase: Unauthorized (401)
  [   344]  [2026-07-07T16:51:17.123Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-releases/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_test has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
  [   345]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-public/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_public has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)
  [   346]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/3rdParty/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_3rdparty has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_3rdparty (https://nexusprod.corp.intranet:8443/repository/3rdParty/): status code: 401, reason phrase: Unauthorized (401)
  [   347]  [2026-07-07T16:51:17.124Z] [WARNING] Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
```

#### Hit 2 — `GENERAL_ERROR` at console line **350**

> **Failing line:** `[2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-releases/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_test has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)`

```text
  [   347]  [2026-07-07T16:51:17.124Z] [WARNING] Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
  [   348]  [2026-07-07T16:51:17.124Z] [WARNING] Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)
  [   349]  [2026-07-07T16:51:17.124Z] [WARNING] Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_3rdparty (https://nexusprod.corp.intranet:8443/repository/3rdParty/): status code: 401, reason phrase: Unauthorized (401)
  [   350]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-releases/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_test has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
  [   351]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-public/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_public has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)
  [   352]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/3rdParty/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_3rdparty has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_3rdparty (https://nexusprod.corp.intranet:8443/repository/3rdParty/): status code: 401, reason phrase: Unauthorized (401)
  [   353]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:query/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-releases/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_test has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
  [   354]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:query/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-public/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_public has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)
  [   355]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:query/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/3rdParty/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_3rdparty has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_3rdparty (https://nexusprod.corp.intranet:8443/repository/3rdParty/): status code: 401, reason phrase: Unauthorized (401)
  [   356]  [2026-07-07T16:51:17.125Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-releases/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_test has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
```

#### Hit 3 — `GENERAL_ERROR` at console line **357**

> **Failing line:** `[2026-07-07T16:51:17.125Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-public/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_public has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)`

```text
  [   354]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:query/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-public/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_public has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)
  [   355]  [2026-07-07T16:51:17.124Z] [WARNING] io.cucumber:query/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/3rdParty/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_3rdparty has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:query/maven-metadata.xml from/to nexus_3rdparty (https://nexusprod.corp.intranet:8443/repository/3rdParty/): status code: 401, reason phrase: Unauthorized (401)
  [   356]  [2026-07-07T16:51:17.125Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-releases/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_test has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_test (https://nexusprod.corp.intranet:8443/repository/maven-releases/): status code: 401, reason phrase: Unauthorized (401)
  [   357]  [2026-07-07T16:51:17.125Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/maven-public/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_public has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_public (https://nexusprod.corp.intranet:8443/repository/maven-public/): status code: 401, reason phrase: Unauthorized (401)
  [   358]  [2026-07-07T16:51:17.125Z] [WARNING] io.cucumber:messages/maven-metadata.xml failed to transfer from https://nexusprod.corp.intranet:8443/repository/3rdParty/ during a previous attempt. This failure was cached in the local repository and resolution will not be reattempted until the update interval of nexus_3rdparty has elapsed or updates are forced. Original error: Could not transfer metadata io.cucumber:messages/maven-metadata.xml from/to nexus_3rdparty (https://nexusprod.corp.intranet:8443/repository/3rdParty/): status code: 401, reason phrase: Unauthorized (401)
  [   359]  [2026-07-07T16:51:19.050Z] [INFO] Artifact com.fasterxml.jackson:jackson-bom:pom:2.21.1 is present in the local repository, but cached from a remote repository ID that is unavailable in current build context, verifying that is downloadable from [central (https://repo.maven.apache.org/maven2, default, releases), central-snapshots (https://central.sonatype.com/repository/maven-snapshots, default, snapshots)]
  [   360]  [2026-07-07T16:51:19.629Z] [INFO] Artifact org.apache.commons:commons-text:jar:1.15.0 is present in the local repository, but cached from a remote repository ID that is unavailable in current build context, verifying that is downloadable from [central (https://repo.maven.apache.org/maven2, default, releases)]
  [   361]  [2026-07-07T16:51:19.629Z] [INFO] Artifact commons-net:commons-net:jar:3.12.0 is present in the local repository, but cached from a remote repository ID that is unavailable in current build context, verifying that is downloadable from [central (https://repo.maven.apache.org/maven2, default, releases)]
  [   362]  [2026-07-07T16:51:19.629Z] [INFO] Artifact com.google.guava:guava:jar:33.5.0-jre is present in the local repository, but cached from a remote repository ID that is unavailable in current build context, verifying that is downloadable from [central (https://repo.maven.apache.org/maven2, default, releases)]
  [   363]  [2026-07-07T16:51:19.629Z] [INFO] Artifact com.google.guava:failureaccess:jar:1.0.3 is present in the local repository, but cached from a remote repository ID that is unavailable in current build context, verifying that is downloadable from [central (https://repo.maven.apache.org/maven2, default, releases)]
```

#### Hit 4 — `GENERAL_ERROR` at console line **642**

> **Failing line:** `[2026-07-07T16:51:43.799Z] ERROR StatusLogger Log4j2 could not find a logging implementation. Please add log4j-core to the classpath. Using SimpleLogger to log to the console...`

```text
  [   639]  [2026-07-07T16:51:43.799Z] 18:51:43.447 [main] INFO  c.c.i.q.e.t.s.GlobalSetupHooks - STAF Environment Key: TEST2
  [   640]  [2026-07-07T16:51:43.799Z] 18:51:43.447 [main] INFO  c.c.i.q.e.t.s.GlobalSetupHooks - Using XML file: public_eis.xml
  [   641]  [2026-07-07T16:51:43.799Z] 18:51:43.491 [main] INFO  c.c.i.q.e.t.s.GlobalSetupHooks - === Environment Initialized Successfully ===
  [   642]  [2026-07-07T16:51:43.799Z] ERROR StatusLogger Log4j2 could not find a logging implementation. Please add log4j-core to the classpath. Using SimpleLogger to log to the console...
  [   643]  [2026-07-07T16:51:45.700Z] 18:51:45.181 [main] INFO  c.c.i.q.e.t.s.l.LoginPageSteps - Scenario Tags: [@SELF-SERVICE-TEST2-REGRESSION-DELIVER-FILES, @TEST_PSEIS-96180, @SELF-SERVICE-TEST2-REGRESSION-DELIVER-FILES]
  [   644]  [2026-07-07T16:51:45.700Z] Target Environment determined from tags: TEST2
  [   645]  [2026-07-07T16:51:45.700Z] 18:51:45.181 [main] INFO  c.c.i.q.e.t.s.l.LoginPageSteps - Target Environment is: TEST2
  [   646]  [2026-07-07T16:51:45.700Z] 18:51:45.182 [main] INFO  c.c.i.q.e.t.s.l.LoginPageSteps - Expected URL: https://test2.eis.lumen.com/admin-ui/login
  [   647]  [2026-07-07T16:51:45.700Z] 18:51:45.267 [main] INFO  n.s.c.w.d.ChromeDriverProvider - Starting Chrome driver instance with capabilities:
  [   648]  [2026-07-07T16:51:45.700Z] 18:51:45.269 [main] INFO  n.s.c.w.d.ChromeDriverProvider - Capabilities {acceptInsecureCerts: true, browserName: chrome, goog:chromeOptions: {args: [--headless=new, --no-sandbox, --force-device-scale-factor..., --window-size=1920,1080, --remote-allow-origins=*, remote-allow-origins=*], extensions: [], prefs: {download.directory_upgrade: true, download.prompt_for_download: false, profile.default_content_setting_values.automatic_downloads: 1}}}
```

#### Hit 5 — `GENERAL_ERROR` at console line **661**

> **Failing line:** `[2026-07-07T16:53:04.368Z] Error Message:No files found in downloads folder with expected name: 5-KGCD8FTX_Billing Files`

```text
  [   658]  [2026-07-07T16:53:04.368Z] 18:52:56.962 [main] INFO  c.c.i.q.e.t.s.EISStepDefinition - Planned (total) Gherkin steps for scenario: 6
  [   659]  [2026-07-07T16:53:04.368Z] 18:52:57.021 [main] INFO  c.c.i.q.e.t.s.EISStepDefinition - [TIME SAVINGS] - TAG NAMES: [@SELF-SERVICE-TEST2-REGRESSION-DELIVER-FILES, @TEST_PSEIS-96180, @SELF-SERVICE-TEST2-REGRESSION-DELIVER-FILES]
  [   660]  [2026-07-07T16:53:04.368Z] 18:52:57.074 [main] INFO  c.c.i.q.e.t.u.UtilityStepLibrary - Failed Step: 3
  [   661]  [2026-07-07T16:53:04.368Z] Error Message:No files found in downloads folder with expected name: 5-KGCD8FTX_Billing Files
  [   662]  [2026-07-07T16:53:04.368Z] Percent complete: 50.0%
  [   663]  [2026-07-07T16:53:04.368Z] 18:52:57.077 [main] INFO  c.c.i.q.e.t.s.EISStepDefinition - Scenario status (final): FAILED
  [   664]  [2026-07-07T16:53:04.368Z] 18:52:57.922 [main] INFO  c.c.i.q.e.t.s.GlobalSetupHooks - === Global AfterAll Teardown ===
  [   665]  [2026-07-07T16:53:04.368Z] 18:52:57.922 [main] INFO  c.c.i.q.e.t.s.EISStepDefinition - Current Repo:/app/jenkins/workspace_TEST2_11
  [   666]  [2026-07-07T16:53:04.368Z] 18:52:57.927 [main] INFO  c.c.i.q.e.t.u.AutomationMetrics - [Automation Metrics] No PASSED tests found requiring updates. Skipping DB work.
  [   667]  [2026-07-07T16:53:04.368Z] 18:52:57.927 [main] INFO  c.c.i.q.e.t.u.AutomationMetrics - [Automation Metrics] Test Result 1 Pass Rate: 0.5
```

#### Hit 6 — `TEST_FAILURE` at console line **675**

> **Failing line:** `[2026-07-07T16:53:04.368Z] [ERROR] Tests run: 764, Failures: 1, Errors: 0, Skipped: 763, Time elapsed: 79.08 s <<< FAILURE! -- in com.ctl.it.qa.eis.tests.EISTestRunner`

```text
  [   672]  [2026-07-07T16:53:04.368Z] 18:52:58.658 [main] INFO  c.ctl.it.qa.eis.tools.steps.EISSteps - ROLE: Metrics_DB
  [   673]  [2026-07-07T16:53:04.368Z] 18:52:58.893 [main] INFO  c.c.i.q.e.t.u.AutomationMetrics - [Automation Metrics] TEST_RESULTS batch insert complete. (inserted rows=1)
  [   674]  [2026-07-07T16:53:04.368Z] 18:52:58.897 [main] INFO  c.c.i.q.e.t.u.AutomationMetrics - [Automation Metrics] Not a SANITY test, skipping environment stability metrics.
  [   675]  [2026-07-07T16:53:04.368Z] [ERROR] Tests run: 764, Failures: 1, Errors: 0, Skipped: 763, Time elapsed: 79.08 s <<< FAILURE! -- in com.ctl.it.qa.eis.tests.EISTestRunner
  [   676]  [2026-07-07T16:53:04.368Z] [ERROR] com.ctl.it.qa.eis.tests.EISTestRunner.Validate delivery file status is pending and trigger deliver files action from ProdBip stage -- Time elapsed: 75.01 s <<< FAILURE!
  [   677]  [2026-07-07T16:53:04.368Z] org.opentest4j.AssertionFailedError: No files found in downloads folder with expected name: 5-KGCD8FTX_Billing Files
  [   678]  [2026-07-07T16:53:04.368Z] 	at com.ctl.it.qa.eis.tools.steps.invoicing.InvoicingStepLibrary.validate_BI_file_from_Invoice_Generation_Status_page(InvoicingStepLibrary.java:127)
  [   679]  [2026-07-07T16:53:04.368Z] 	at com.ctl.it.qa.eis.tools.steps.invoicing.InvoicingStepLibrary$ByteBuddy$I7Hkcidg.validate_BI_file_from_Invoice_Generation_Status_page$accessor$J51HgHhm(Unknown Source)
  [   680]  [2026-07-07T16:53:04.368Z] 	at java.base/java.lang.reflect.Method.invoke(Method.java:580)
  [   681]  [2026-07-07T16:53:04.368Z] 	at net.thucydides.core.steps.StepInterceptor.invokeMethod(StepInterceptor.java:545)
```

#### Hit 7 — `TEST_FAILURE` at console line **698**

> **Failing line:** `[2026-07-07T16:53:04.368Z] [ERROR] Tests run: 324, Failures: 1, Errors: 0, Skipped: 323`

```text
  [   695]  [2026-07-07T16:53:04.368Z] [ERROR] Failures: 
  [   696]  [2026-07-07T16:53:04.368Z] [ERROR]   EISTestRunner.Validate delivery file status is pending and trigger deliver files action from ProdBip stage No files found in downloads folder with expected name: 5-KGCD8FTX_Billing Files
  [   697]  [2026-07-07T16:53:04.368Z] [INFO] 
  [   698]  [2026-07-07T16:53:04.368Z] [ERROR] Tests run: 324, Failures: 1, Errors: 0, Skipped: 323
  [   699]  [2026-07-07T16:53:04.368Z] [INFO] 
  [   700]  [2026-07-07T16:53:04.368Z] [INFO] 
  [   701]  [2026-07-07T16:53:04.368Z] [INFO] --- serenity:5.3.10:aggregate (serenity-reports) @ EIS-FEDERAL-PORTAL ---
  [   702]  [2026-07-07T16:53:04.368Z] [INFO] Artifact org.jetbrains.kotlin:kotlin-stdlib:jar:2.3.0 is present in the local repository, but cached from a remote repository ID that is unavailable in current build context, verifying that is downloadable from [central (https://repo.maven.apache.org/maven2, default, releases)]
  [   703]  [2026-07-07T16:53:04.369Z] [INFO] Artifact com.ibm.icu:icu4j:jar:72.1 is present in the local repository, but cached from a remote repository ID that is unavailable in current build context, verifying that is downloadable from [central (https://repo.maven.apache.org/maven2, default, releases)]
  [   704]  [2026-07-07T16:53:04.369Z] [INFO] Artifact es.nitaur.markdown:txtmark:jar:0.16 is present in the local repository, but cached from a remote repository ID that is unavailable in current build context, verifying that is downloadable from [central (https://repo.maven.apache.org/maven2, default, releases)]
```

#### Hit 8 — `GENERAL_ERROR` at console line **784**

> **Failing line:** `[2026-07-07T16:53:10.907Z] [INFO]   ✓ Error reports`

```text
  [   781]  [2026-07-07T16:53:05.563Z] [INFO]   ✓ Summary reports
  [   782]  [2026-07-07T16:53:10.907Z] [INFO]   ✓ Requirements reports
  [   783]  [2026-07-07T16:53:10.907Z] [INFO]   ✓ Result reports
  [   784]  [2026-07-07T16:53:10.907Z] [INFO]   ✓ Error reports
  [   785]  [2026-07-07T16:53:10.907Z] [INFO] 
  [   786]  [2026-07-07T16:53:10.907Z] [INFO] Reports generated in 7.1 secs
  [   787]  [2026-07-07T16:53:10.907Z] [INFO] 
  [   788]  [2026-07-07T16:53:10.907Z] [INFO] 📊 Interactive Report: file:///app/jenkins/workspace_TEST2_11/target/site/serenity/index.html
  [   789]  [2026-07-07T16:53:10.907Z] [INFO] 
  [   790]  [2026-07-07T16:53:10.907Z] [INFO] --- failsafe:3.5.6:verify (default) @ EIS-FEDERAL-PORTAL ---
```

#### Hit 9 — `BUILD_FAILURE` at console line **797**

> **Failing line:** `[2026-07-07T16:53:10.907Z] [INFO] BUILD FAILURE`

```text
  [   794]  [2026-07-07T16:53:10.907Z] [INFO] This project has been banned from the build due to previous failures.
  [   795]  [2026-07-07T16:53:10.907Z] [INFO] ------------------------------------------------------------------------
  [   796]  [2026-07-07T16:53:10.907Z] [INFO] ------------------------------------------------------------------------
  [   797]  [2026-07-07T16:53:10.907Z] [INFO] BUILD FAILURE
  [   798]  [2026-07-07T16:53:10.907Z] [INFO] ------------------------------------------------------------------------
  [   799]  [2026-07-07T16:53:10.907Z] [INFO] Total time:  01:56 min
  [   800]  [2026-07-07T16:53:10.907Z] [INFO] Finished at: 2026-07-07T18:53:10+02:00
  [   801]  [2026-07-07T16:53:10.907Z] [INFO] ------------------------------------------------------------------------
  [   802]  [2026-07-07T16:53:10.907Z] [ERROR] Failed to execute goal org.apache.maven.plugins:maven-failsafe-plugin:3.5.6:verify (default) on project EIS-FEDERAL-PORTAL: There are test failures.
  [   803]  [2026-07-07T16:53:10.907Z] [ERROR] 
```

#### Hit 10 — `GENERAL_ERROR` at console line **814**

> **Failing line:** `[2026-07-07T16:53:10.911Z] ERROR: script returned exit code 1`

```text
  [   811]  [2026-07-07T16:53:10.907Z] [ERROR] For more information about the errors and possible solutions, please read the following articles:
  [   812]  [2026-07-07T16:53:10.907Z] [ERROR] [Help 1] http://cwiki.apache.org/confluence/display/MAVEN/MojoFailureException
  [   813]  [Pipeline] }
  [   814]  [2026-07-07T16:53:10.911Z] ERROR: script returned exit code 1
  [   815]  [2026-07-07T16:53:10.911Z] Setting overall build result to FAILURE
  [   816]  [Pipeline] // catchError
  [   817]  [Pipeline] fileExists
  [   818]  [Pipeline] echo
  [   819]  [2026-07-07T16:53:10.947Z] INFO: Skipping jslPublishCucumberReport in PR validation to avoid JSL_QA_REPORT_STASH failures for TEST2
  [   820]  [Pipeline] fileExists
```

---
