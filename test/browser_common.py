# Copyright 2025 The Emscripten Authors.  All rights reserved.
# Emscripten is available under two separate licenses, the MIT license and the
# University of Illinois/NCSA Open Source License.  Both these licenses can be
# found in the LICENSE file.

import atexit
import json
import logging
import os
import plistlib
import queue
import re
import select
import shlex
import shutil
import socket
import subprocess
import threading
import time
import webbrowser
from enum import Enum
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, unquote_plus, urlparse

import common
import psutil
from common import (
  EMCC,
  TEST_ROOT,
  RunnerCore,
  compiler_for,
  create_file,
  errlog,
  force_delete_dir,
  maybe_test_file,
  read_file,
  record_flaky_test,
  test_file,
)

import emrun
from tools import feature_matrix, utils
from tools.feature_matrix import OLDEST_SUPPORTED_FIREFOX, UNSUPPORTED
from tools.utils import LINUX, MACOS, WINDOWS, exit_with_error, memoize, path_from_root, read_binary

logger = logging.getLogger('common')

# User can specify an environment variable EMTEST_BROWSER to force the browser
# test suite to run using another browser command line than the default system
# browser. If only the path to the browser executable is given, the tests
# will run in headless mode with a temporary profile with the same options
# used in CI. To use a custom start command specify the executable and command
# line flags.
#
# Note that when specifying EMTEST_BROWSER to run tests on a Safari browser:
# the command line must point to the root of the app bundle, and not to the
# Safari executable inside the bundle. I.e. pass EMTEST_BROWSER=/Applications/Safari.app
# instead of EMTEST_BROWSER=/Applications/Safari.app/Contents/MacOS/Safari
#
# There are two special values that can be used here if running in an actual
# browser is not desired:
#  EMTEST_BROWSER=0 : This will disable the actual running of the test and simply
#                     verify that it compiles and links.
#  EMTEST_BROWSER=node : This will attempt to run the browser test under node.
#                        For most browser tests this does not work, but it can
#                        be useful for running pthread tests under node.
EMTEST_BROWSER = None
EMTEST_BROWSER_AUTO_CONFIG = None
EMTEST_HEADLESS = None
EMTEST_CAPTURE_STDIO = int(os.getenv('EMTEST_CAPTURE_STDIO', '0'))

# Path to an unpacked Chrome extension implementing the Cross-Origin Storage
# polyfill.  When set, the extension is loaded via --load-extension when
# launching a Chromium-based browser, enabling the COS browser test paths.
# Point this at a local clone of:
#   https://github.com/web-ai-community/cross-origin-storage-extension
# (the directory that contains manifest.json).
# TODO: Remove this once Chromium ships COS natively (even behind a flag),
# and update the browser test to use that flag instead.
EMTEST_COS_EXTENSION_PATH = os.getenv('EMTEST_COS_EXTENSION_PATH', '')

# Triggers the browser to restart after every given number of tests.
# 0: Disabled (reuse the browser instance to run all tests. Default)
# 1: Restart a fresh browser instance for every browser test.
# 2,3,...: Restart a fresh browser instance after given number of tests have been run in it.
# Helps with e.g. https://bugzil.la/1992558
EMTEST_RESTART_BROWSER_EVERY_N_TESTS = os.getenv('EMTEST_RESTART_BROWSER_EVERY_N_TESTS')

DEFAULT_BROWSER_DATA_DIR = path_from_root('out/browser-profile')

browser_spawn_lock_filename = path_from_root('out/browser_spawn_lock')


class Reporting(Enum):
  """Browser reporting method.

  When running browser tests we normally automatically include support
  code for reporting results back to the browser.  This enum allows tests
  to decide what type of support code they need/want.
  """

  NONE = 0
  # Include the JS helpers for reporting results
  JS_ONLY = 1
  # Include C/C++ reporting code (REPORT_RESULT macros) as well as JS helpers
  FULL = 2


def list_processes_by_name(exe_name):
  procs = []
  if exe_name:
    # Do not use psutil.process_iter() here: it caches the names of processes by their
    # pid. If the pid of a browser process has been reused since the previous call,
    # another program (e.g. a compiler) would be mistaken for the browser and killed.
    for pid in psutil.pids():
      try:
        proc = psutil.Process(pid)
        exe = proc.exe()
        if exe and exe_name in exe.replace('\\', '/').split('/'):
          procs.append(proc)
      except (psutil.NoSuchProcess, psutil.AccessDenied): # E.g. "process no longer exists (pid=13132)" (code raced to list the processes and to query them)
        pass

  return procs


def terminate_list_of_processes(proc_list):
  for proc in proc_list:
    try:
      proc.terminate()
      # If the browser doesn't shut down gracefully (in response to SIGTERM)
      # after 2 seconds kill it with force (SIGKILL).
      try:
        proc.wait(2)
      except (subprocess.TimeoutExpired, psutil.TimeoutExpired):
        logger.info('Browser did not respond to `terminate`.  Using `kill`')
        proc.kill()
        proc.wait()
    except (psutil.NoSuchProcess, ProcessLookupError):
      pass


def init(force_browser_process_termination):
  utils.delete_file(browser_spawn_lock_filename)
  utils.delete_file(f'{browser_spawn_lock_filename}_counter')
  if force_browser_process_termination or os.getenv('EMTEST_FORCE_BROWSER_PROCESS_TERMINATION'):
    config = get_browser_config()

    if config and hasattr(config, 'executable_name'):
      def terminate_all_browser_processes():
        procs = list_processes_by_name(config.executable_name)
        if len(procs) > 0:
          print(f'Terminating {len(procs)} stray browser processes.')
          terminate_list_of_processes(procs)

      atexit.register(terminate_all_browser_processes)
      terminate_all_browser_processes()


def find_browser_test_file(filename):
  """Looks for files in test/browser and then in test/."""
  if not os.path.exists(filename):
    fullname = test_file('browser', filename)
    if not os.path.exists(fullname):
      fullname = test_file(filename)
    filename = fullname
  return filename


@memoize
def get_safari_version():
  if not is_safari():
    return UNSUPPORTED
  plist_path = os.path.join(shlex.split(EMTEST_BROWSER)[0], 'Contents', 'version.plist')
  version_str = plistlib.load(open(plist_path, 'rb')).get('CFBundleShortVersionString')
  # Split into parts (major.minor.patch)
  parts = (version_str.split('.') + ['0', '0', '0'])[:3]
  # Convert each part into integers, discarding any trailing string, e.g. '13a' -> 13.
  parts = [int(re.match(r"\d+", s).group()) if re.match(r"\d+", s) else 0 for s in parts]
  # Return version as XXYYZZ
  return parts[0] * 10000 + parts[1] * 100 + parts[2]


@memoize
def get_firefox_version():
  if not is_firefox():
    return UNSUPPORTED
  exe_path = shutil.which(shlex.split(EMTEST_BROWSER)[0])
  ini_path = os.path.join(os.path.dirname(exe_path), '../Resources/platform.ini' if MACOS else 'platform.ini')
  # On Linux, Firefox system installation uses a specific directory structure,
  # where platform.ini is not located in same directory as the browser executable.
  if LINUX and exe_path.startswith('/usr/bin/'):
    def find_system_firefox_platform_ini():
      for path in ['/usr/lib/firefox-esr/', '/usr/lib/firefox/']:
        ini = os.path.join(path, 'platform.ini')
        if os.path.isfile(ini):
          return ini

    ini_path = find_system_firefox_platform_ini()
    if not ini_path:
      logger.warning(f'Firefox browser detected in {EMTEST_BROWSER}, but could not find Firefox platform.ini to detect Firefox version. Assuming OLDEST_SUPPORTED_FIREFOX={OLDEST_SUPPORTED_FIREFOX}')
      return OLDEST_SUPPORTED_FIREFOX

  # Extract the first numeric part before any dot (e.g. "Milestone=102.15.1" → 102)
  m = re.search(r"^Milestone=(.*)$", read_file(ini_path), re.MULTILINE)
  milestone = m.group(1).strip()
  version = int(re.match(r"(\d+)", milestone).group(1))
  # On Nightly and Beta, e.g. 145.0a1, pretend it to still mean version 144,
  # since it is a pre-release version
  if any(c in milestone for c in ('a', 'b')):
    version -= 1
  return version


@memoize
def get_chrome_version():
  if not is_chrome():
    return UNSUPPORTED
  exe = shlex.split(EMTEST_BROWSER)[0]
  if WINDOWS:
    cmd = ['powershell', '-NoProfile', '-Command', f'(Get-Item "{exe}").VersionInfo.ProductVersion']
  else:
    if exe.endswith('.app'):
      exe = os.path.join(exe, 'Contents/MacOS/Google Chrome')
    cmd = [exe, '--version']
  version = subprocess.check_output(cmd, text=True)
  return int(re.search(r'\b(\d+)\.', version).group(1))


@memoize
def restart_browser_every_n_tests():
  """Returns after how many tests to restart the browser, or 0 for never."""
  if EMTEST_RESTART_BROWSER_EVERY_N_TESTS is not None:
    return int(EMTEST_RESTART_BROWSER_EVERY_N_TESTS)
  # Chrome 121-125 leak each page that runs a script file in an <iframe>.
  # The leak is in the "local compile hints" experiment, which Chrome for
  # Testing enables only on Windows. It was fixed in Chrome 126 by
  # https://chromium-review.googlesource.com/c/chromium/src/+/5490233
  if WINDOWS and is_chrome() and 121 <= get_chrome_version() < 126:
    return 30
  return 0


def browser_should_skip_feature(skip_env_var, feature):
  # If an env. var. EMTEST_LACKS_x to skip the given test is set (to either
  # value 0 or 1), don't bother checking if current browser supports the feature
  # - just unconditionally run the test, or skip the test.
  if os.getenv(skip_env_var) is not None:
    return int(os.getenv(skip_env_var)) != 0

  # If there is no Feature object associated with this capability, then we
  # should run the test.
  if feature is None:
    return False

  # If EMTEST_AUTOSKIP=0, also never skip.
  if os.getenv('EMTEST_AUTOSKIP') == '0':
    return False

  # Otherwise EMTEST_AUTOSKIP=1 or EMTEST_AUTOSKIP is not set: check whether
  # the current browser supports the test or not.
  min_required = feature_matrix.min_browser_versions[feature]
  not_supported = get_chrome_version() < min_required['chrome'] or get_firefox_version() < min_required['firefox'] or get_safari_version() < min_required['safari']

  # Current browser does not support the test, and EMTEST_AUTOSKIP is not set?
  # Then error out to have end user decide what to do in this situation.
  if not_supported and os.getenv('EMTEST_AUTOSKIP') is None:
    return 'error'

  # Report whether to skip the test based on browser support.
  return not_supported


# Default flags used to run browsers in CI testing:
class ChromeConfig:
  data_dir_flag = '--user-data-dir='
  default_flags = (
    '--no-first-run -start-maximized --enable-features=JavaScriptSourcePhaseImports',
    # Chrome requires --no-sandbox when running as root (e.g. inside Docker
    # containers on CircleCI): https://crbug.com/638180
    *(('--no-sandbox',) if not WINDOWS and os.geteuid() == 0 else ()),
    # Render WebGL with the SwiftShader software renderer when requested
    # (e.g. on runners without a GPU).
    *(('--enable-unsafe-swiftshader --use-gl=swiftshader',) if utils.get_env_bool('EMTEST_SWIFTSHADER') else ()),
    '--enable-experimental-webassembly-features',
    # Expose the WebGL extensions that are still in draft status, e.g.
    # WEBGL_draw_instanced_base_vertex_base_instance, so that the tests of them
    # are run.
    '--enable-webgl-draft-extensions',
    '--enable-blink-features=AudioWorkletSharedPort',
    # The runners lack sound hardware so fallback to a dummy device (and
    # bypass the user gesture so audio tests work without interaction)
    '--use-fake-device-for-media-stream --autoplay-policy=no-user-gesture-required',
    # Cache options.
    '--disk-cache-size=1 --media-cache-size=1 --disable-application-cache',
    # Disable various background tasks downloads (e.g. updates).
    '--disable-background-networking',
    # Do not check for updates to the components of Chrome.
    '--disable-component-update',
    # Chrome still contacts some Google services on its own even with the above
    # flags. Block them by sending everything except localhost to a proxy that does
    # not exist (nothing listens on port 9, the discard protocol).
    '--proxy-server=127.0.0.1:9',
    # Disable native password pop-ups
    '--password-store=basic',
    # On macOS, do not read the key for encrypting cookies from the keychain of
    # the user. That would pop up an interactive macOS prompt that asks for
    # permission to access the keychain, and the browser hangs without loading
    # any pages until the prompt is answered.
    '--use-mock-keychain',
    # Send console messages to browser stderr
    '--enable-logging=stderr',
    # Disabled Chrome features.
    # - MediaRouter, DialMediaRouteProvider: Do not search the local network for
    #   Cast devices. On macOS that search can pop up an interactive OS prompt
    #   "Allow Google Chrome for Testing to find devices on local networks?".
    # - CalculateNativeWinOcclusion: On Windows, do not track at all whether a
    #   window is covered by the windows of other applications. Only needed
    #   for non-headless runs, like the flags in the group below.
    # - MojoChannelAssociatedSendUsesRunOrPostTask: This experiment, enabled by
    #   default in Chrome for Testing, occasionally makes Chrome kill the tab
    #   when the harness navigates its <iframe> to the next test.
    # - NetworkTimeServiceQuerying: Do not ask a Google server for the time.
    # - OptimizationHints: Do not download page optimization hints and models.
    '--disable-features=MediaRouter,DialMediaRouteProvider,CalculateNativeWinOcclusion,MojoChannelAssociatedSendUsesRunOrPostTask,NetworkTimeServiceQuerying,OptimizationHints',

    # The flags below are only needed for non-headless runs. In headless mode
    # (EMTEST_HEADLESS=1) the browser has no windows on the desktop that other
    # windows could cover.
    #
    # Keep running timers and requestAnimationFrame() at full rate in windows
    # that are covered by another window. When tests run in parallel, each
    # browser instance has its own window, and all but the topmost one of them
    # are occluded.
    '--disable-backgrounding-occluded-windows',
    # Likewise, do not throttle timers in pages that are in the background, and
    # do not lower the priority of their renderer processes.
    '--disable-background-timer-throttling',
    '--disable-renderer-backgrounding',
  )
  headless_flags = '--headless=new --window-size=1024,768'

  @staticmethod
  def configure(data_dir):
    """Chrome has no special configuration step."""

  @staticmethod
  def window_rect_flags(x, y, width, height):
    return f'--window-position={x},{y} --window-size={width},{height}'

  @staticmethod
  def open_url_args(url):
    return [url]


# Firefox contacts many online services on its own (push notifications, remote
# settings, captive portal detection, updates, new tab page content etc.), and the
# set of services varies by version. Turn off the known ones, and block the rest by
# sending everything except localhost to a proxy that does not exist.
# These are not part of emrun.FIREFOX_PREFS, since pages that are run with emrun may
# need the network.
FIREFOX_OFFLINE_PREFS = '''
// Use the proxy that is configured with the prefs below
// (Added in Firefox 1.0, https://github.com/mozilla-firefox/firefox/commit/c4cc52826abd53e1121e4234d719cfd89ce58093)
user_pref("network.proxy.type", 1);

// Send HTTP requests to a proxy that does not exist (nothing listens on port 9, the discard protocol)
// (Added in Firefox 1.0, https://github.com/mozilla-firefox/firefox/commit/c4cc52826abd53e1121e4234d719cfd89ce58093)
user_pref("network.proxy.http", "127.0.0.1");

// Send HTTP requests to a proxy that does not exist (nothing listens on port 9, the discard protocol)
// (Added in Firefox 1.0, https://github.com/mozilla-firefox/firefox/commit/c4cc52826abd53e1121e4234d719cfd89ce58093)
user_pref("network.proxy.http_port", 9);

// Send HTTPS requests to a proxy that does not exist
// (Added in Firefox 1.0, https://github.com/mozilla-firefox/firefox/commit/c4cc52826abd53e1121e4234d719cfd89ce58093)
user_pref("network.proxy.ssl", "127.0.0.1");

// Send HTTPS requests to a proxy that does not exist
// (Added in Firefox 1.0, https://github.com/mozilla-firefox/firefox/commit/c4cc52826abd53e1121e4234d719cfd89ce58093)
user_pref("network.proxy.ssl_port", 9);

// Connect directly to the test server
// (Added in Firefox 1.0, https://github.com/mozilla-firefox/firefox/commit/c4cc52826abd53e1121e4234d719cfd89ce58093)
user_pref("network.proxy.no_proxies_on", "localhost, 127.0.0.1");

// Don't download lists of malware sites
// (Added in Firefox 3, https://bugzil.la/389501)
user_pref("browser.safebrowsing.malware.enabled", false);

// Don't look up downloaded files from an online service
// (Added in Firefox 34, https://bugzil.la/1057848)
user_pref("browser.safebrowsing.downloads.enabled", false);

// Don't keep a connection open to the push notification service
// (Added in Firefox 40, https://bugzil.la/1038811)
user_pref("dom.push.connection.enabled", false);

// Don't check if there is a captive portal between the browser and the internet
// (Added in Firefox 42, https://bugzil.la/1048131)
user_pref("network.captive-portal-service.enabled", false);

// Don't download the tracking protection lists
// (Added in Firefox 43, https://bugzil.la/1198030)
user_pref("browser.safebrowsing.provider.mozilla.updateURL", "");

// Don't download lists of blocked plugin content
// (Added in Firefox 47, https://bugzil.la/1237198)
user_pref("browser.safebrowsing.blockedURIs.enabled", false);

// Don't download blocklists, search engine configuration, experiments etc. from Remote Settings.
// Beta and release versions only obey this pref if launch_env() below is also used.
// (Added in Firefox 49, https://bugzil.la/1266235)
user_pref("services.settings.server", "data:,#remote-settings-dummy/v1");

// Don't download lists of phishing sites
// (Added in Firefox 50, https://bugzil.la/1025965)
user_pref("browser.safebrowsing.phishing.enabled", false);

// Don't download the OpenH264 and Widevine media plugins. (Clearing media.gmp-manager.url is not enough, since
// Firefox then downloads them from built-in addresses)
// (Added in Firefox 52, https://bugzil.la/1267495)
user_pref("media.gmp-manager.updateEnabled", false);

// Don't show sponsored stories on the new tab page
// (Added in Firefox 58, https://bugzil.la/1407657)
user_pref("browser.newtabpage.activity-stream.showSponsored", false);

// Don't run Normandy experiments
// (Added in Firefox 60, https://bugzil.la/1436113. Removed in Firefox 163, https://bugzil.la/2084356)
user_pref("app.normandy.enabled", false);

// Don't update the built-in system add-ons
// (Added in Firefox 62, https://bugzil.la/1428459)
user_pref("extensions.systemAddon.update.enabled", false);

// Don't check if IPv4, IPv6 and DNS connections to the internet work
// (Added in Firefox 65, https://bugzil.la/1460537)
user_pref("network.connectivity-service.enabled", false);

// Don't ask an online service which country the browser is in
// (Added in Firefox 78, https://bugzil.la/1627538)
user_pref("browser.region.network.url", "");

// Don't download stories for the new tab page
// (Added in Firefox 78, https://bugzil.la/1446276)
user_pref("browser.newtabpage.activity-stream.feeds.system.topstories", false);

// Don't show sponsored sites on the new tab page
// (Added in Firefox 83, https://bugzil.la/1668473)
user_pref("browser.newtabpage.activity-stream.showSponsoredTopSites", false);

// Don't download the list of sponsored sites for the new tab page
// (Added in Firefox 90, https://bugzil.la/1707700)
user_pref("browser.topsites.contile.enabled", false);

// Don't let the browser's own requests connect directly when the proxy fails
// (Added in Firefox 91, https://bugzil.la/1720221)
user_pref("network.proxy.failover_direct", false);

// Don't let the browser's own requests bypass the proxy
// (Added in Firefox 95, https://bugzil.la/1732792)
user_pref("network.proxy.allow_bypass", false);

// Don't update any of the Safe Browsing lists
// (Added in Firefox 98, https://bugzil.la/1371576)
user_pref("browser.safebrowsing.update.enabled", false);

// Don't send the daily usage ping
// (Added in Firefox 136, https://bugzil.la/1921218)
user_pref("datareporting.usage.uploadEnabled", false);

// Don't download content for the widgets on the new tab page
// (Added in Firefox 147, https://bugzil.la/1999208)
user_pref("browser.newtabpage.activity-stream.widgets.enabled", false);
'''

FIREFOX_LOGGING_PREFS = '''
// Print the console messages of web pages to stdout, like Chrome does with --enable-logging=stderr.
// This also needs the pref browser.dom.window.dump.enabled, which emrun.FIREFOX_PREFS sets.
user_pref("devtools.console.stdout.content", true);
'''


class FirefoxConfig:
  data_dir_flag = '-profile '
  default_flags = ('-new-instance', '-wait-for-browser')
  headless_flags = '-headless'
  executable_name = common.exe_suffix('firefox')

  @staticmethod
  def configure(data_dir):
    utils.write_file(os.path.join(data_dir, 'user.js'), emrun.FIREFOX_PREFS + FIREFOX_OFFLINE_PREFS + FIREFOX_LOGGING_PREFS)

  @staticmethod
  def launch_env():
    # Let the services.settings.server pref take effect also in beta and release
    # versions. (Added in Firefox 99, https://bugzil.la/1758645)
    return {**os.environ, 'MOZ_REMOTE_SETTINGS_DEVTOOLS': '1'}

  @staticmethod
  def open_url_args(url):
    # Firefox is able to launch URLs by passing them as positional arguments,
    # but not when the -wait-for-browser flag is in use (which we need to be
    # able to track browser liveness). So explicitly use -url option parameter
    # to specify the page to launch. https://bugzil.la/1996614
    return ['-url', url]


class SafariConfig:
  default_flags = ('', )
  executable_name = 'Safari'
  # For the macOS 'open' command, pass
  #   --new: to make a new Safari app be launched, rather than add a tab to an existing Safari process/window
  #   --fresh: do not restore old tabs (e.g. if user had old navigated windows open)
  #   --background: Open the new Safari window behind the current Terminal window, to make following the test run more pleasing (this is for convenience only)
  #   -a <exe_name>: The path to the executable to open, in this case Safari
  launch_prefix = ('open', '--new', '--fresh', '--background', '-a')

  @staticmethod
  def configure(data_dir):
    """Safari has no special configuration step."""

  @staticmethod
  def open_url_args(url):
    # ['--args', '-ApplePersistenceIgnoreState', 'YES'] part has to appear after url for Safari.
    return [url, '--args', '-ApplePersistenceIgnoreState', 'YES']


# checks if browser testing is enabled
def has_browser():
  return EMTEST_BROWSER != '0'


def get_browser():
  return EMTEST_BROWSER


CHROMIUM_BASED_BROWSERS = ['chrom', 'edge', 'opera']


def is_chrome():
  return EMTEST_BROWSER and any(pattern in EMTEST_BROWSER.lower() for pattern in CHROMIUM_BASED_BROWSERS)


def is_firefox():
  return EMTEST_BROWSER and 'firefox' in EMTEST_BROWSER.lower()


def is_safari():
  return EMTEST_BROWSER and 'safari' in EMTEST_BROWSER.lower()


def get_browser_config():
  if is_chrome():
    return ChromeConfig()
  elif is_firefox():
    return FirefoxConfig()
  elif is_safari():
    return SafariConfig()
  return None


def configure_test_browser():
  global EMTEST_BROWSER

  if not has_browser():
    return

  if not EMTEST_BROWSER:
    EMTEST_BROWSER = 'google-chrome'
    if not shutil.which(EMTEST_BROWSER):
      EMTEST_BROWSER = 'firefox'
      if not shutil.which(EMTEST_BROWSER):
        # FIXME: This should really be an error, but this code currently also runs for non-browser tests.
        EMTEST_BROWSER = 'default-browser-not-found'

        if MACOS and os.path.isdir('/Applications/Safari.app'):
          EMTEST_BROWSER = '/Applications/Safari.app'
        elif WINDOWS:
          for browser in [
            f'{os.getenv("ProgramFiles(x86)", "")}\\Microsoft\\Edge\\Application\\msedge.exe',
            f'{os.getenv("ProgramFiles", "")}\\Mozilla Firefox\\firefox.exe',
            f'{os.getenv("LOCALAPPDATA", "")}\\Google\\Chrome SxS\\Application\\chrome.exe']:
            if os.path.isfile(browser):
              EMTEST_BROWSER = browser

  if WINDOWS and '"' not in EMTEST_BROWSER and "'" not in EMTEST_BROWSER:
    # On Windows env. vars canonically use backslashes as directory delimiters, e.g.
    # set EMTEST_BROWSER=C:\Program Files\Mozilla Firefox\firefox.exe
    # and spaces are not escaped. But make sure to also support args, e.g.
    # set EMTEST_BROWSER="C:\Users\clb\AppData\Local\Google\Chrome SxS\Application\chrome.exe" --enable-unsafe-webgpu
    EMTEST_BROWSER = '"' + EMTEST_BROWSER.replace("\\", "\\\\") + '"'
  elif not WINDOWS and os.path.exists(EMTEST_BROWSER):
    # EMTEST_BROWSER may be a bare path to a browser, with no command line args, e.g.
    # EMTEST_BROWSER=/path/to/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing
    # so quote it here.
    EMTEST_BROWSER = shlex.quote(EMTEST_BROWSER)

  if EMTEST_BROWSER_AUTO_CONFIG:
    config = get_browser_config()
    if config:
      EMTEST_BROWSER += ' ' + ' '.join(config.default_flags)
      if EMTEST_HEADLESS == 1:
        EMTEST_BROWSER += f" {config.headless_flags}"
      if EMTEST_COS_EXTENSION_PATH and is_chrome():
        EMTEST_BROWSER += f' --load-extension="{EMTEST_COS_EXTENSION_PATH}"'


# Create a server and a web page. When a test runs, we tell the server about it,
# which tells the web page, which then opens a window with the test. Doing
# it this way then allows the page to close() itself when done.
def is_connection_open(sock):
  """Return False if the other end has closed the given connection.

  Expects that the other end has nothing more to send.
  """
  try:
    readable, _, _ = select.select([sock], [], [], 0)
    return not readable or bool(sock.recv(1, socket.MSG_PEEK))
  except OSError:
    return False


class RequestLog:
  """Records what the browser requests from the test server while a test runs.

  This is used to report where a test got stuck, if it times out.
  """
  # Print only the last requests of tests that send a lot of them.
  MAX_REQUESTS_TO_PRINT = 40
  # The test harness page sends a new /check request about once a second. Allow some
  # more time than that, since browsers slow down the timers of background pages.
  MAX_POLL_INTERVAL = 5

  def __init__(self):
    self.lock = threading.Lock()
    self.last_poll = None
    self.start_test()

  def start_test(self):
    with self.lock:
      self.start = time.monotonic()
      self.command_sent = None
      self.requests = []

  def on_poll(self):
    self.last_poll = time.monotonic()

  def on_command_sent(self):
    self.command_sent = time.monotonic()

  def on_request(self, method, path):
    request = {'name': f'{method} {path}', 'start': time.monotonic(), 'end': None, 'status': None, 'error': None}
    with self.lock:
      self.requests.append(request)
    return request

  def get_report(self, browser_procs):
    """Describe the state of the test that is currently running."""
    now = time.monotonic()
    with self.lock:
      requests = list(self.requests)

    if not any(is_process_running(proc) for proc in browser_procs):
      state = 'the browser process is not running'
    elif self.last_poll is None:
      state = 'the test harness page has not sent any requests'
    elif now - self.last_poll > self.MAX_POLL_INTERVAL:
      state = (f'the test harness page stopped responding {now - self.last_poll:.1f}s ago, so the main thread of the test '
               'is probably blocked, or the browser hangs')
    else:
      state = 'the test harness page still responds, so the test is probably waiting for something that does not happen'
    lines = [f'Browser state: {state}.']

    if self.command_sent is None:
      lines.append('The test harness page did not ask for this test, so it was never started.')
    else:
      lines.append(f'The test was sent to the browser at {self.command_sent - self.start:.3f}s.')

    lines.append(f'Requests from the browser during the {now - self.start:.1f}s that the test ran: {len(requests) or "none"}')
    if len(requests) > self.MAX_REQUESTS_TO_PRINT:
      lines.append(f'  ... (the first {len(requests) - self.MAX_REQUESTS_TO_PRINT} requests are not shown)')
    for request in requests[-self.MAX_REQUESTS_TO_PRINT:]:
      if request['error']:
        result = f'FAILED: {request["error"]}'
      elif request['end'] is None:
        result = f'NOT FINISHED (status {request["status"]})'
      else:
        result = f'{request["status"]}, took {(request["end"] - request["start"]) * 1000:.0f} ms'
      lines.append(f'  {request["start"] - self.start:7.3f}s {request["name"]}: {result}')
    return '\n'.join(lines)


def is_process_running(proc):
  if isinstance(proc, subprocess.Popen):
    return proc.poll() is None
  return proc.is_running()


def make_test_server(in_queue, out_queue, port):
  def wait_for_test(query, connection):
    """Wait for a moment for the next test to become available.

    Returns None if there is no test yet, or if another harness page has been
    opened in the meanwhile.
    """
    deadline = time.monotonic() + HARNESS_POLL_DURATION
    # Do not take a test from the queue if the browser has gone away while waiting,
    # since then the test would be lost.
    while query == BrowserCore.harness_query and is_connection_open(connection):
      try:
        return in_queue.get_nowait()
      except queue.Empty:
        if time.monotonic() >= deadline:
          break
        time.sleep(0.01)
    return None

  class TestServerHandler(SimpleHTTPRequestHandler):
    # The entry of the current request in BrowserCore.request_log.
    logged_request = None

    def handle_one_request(self):
      self.logged_request = None
      try:
        super().handle_one_request()
      except Exception as e:
        if self.logged_request:
          self.logged_request['error'] = repr(e)
        raise
      finally:
        if self.logged_request:
          self.logged_request['end'] = time.monotonic()

    def parse_request(self):
      if not super().parse_request():
        return False
      # The requests of the test harness page are not a part of the test.
      if urlparse(self.path).path not in {'/check', '/run_harness'}:
        self.logged_request = BrowserCore.request_log.on_request(self.command, self.path)
      return True

    def send_response(self, code, message=None):
      if self.logged_request:
        self.logged_request['status'] = int(code)
      super().send_response(code, message)

    # Request header handler for default do_GET() path in
    # SimpleHTTPRequestHandler.do_GET(self) below.
    def send_head(self):
      if self.headers.get('Range'):
        path = self.translate_path(self.path)
        try:
          fsize = os.path.getsize(path)
          f = open(path, 'rb')
        except OSError:
          self.send_error(404, f'File not found {path}')
          return None
        self.send_response(206)
        ctype = self.guess_type(path)
        self.send_header('Content-Type', ctype)
        pieces = self.headers.get('Range').split('=')[1].split('-')
        start = int(pieces[0]) if pieces[0] else 0
        end = int(pieces[1]) if pieces[1] else fsize - 1
        end = min(fsize - 1, end)
        length = end - start + 1
        self.send_header('Content-Range', f'bytes {start}-{end}/{fsize}')
        self.send_header('Content-Length', str(length))
        self.end_headers()
        return f
      else:
        return SimpleHTTPRequestHandler.send_head(self)

    def translate_path(self, path):
      # Python looks up the directory to serve when the browser connects, instead of
      # when it sends a request. Browsers may open spare connections ahead of time, and
      # then use them only after the next test has started in another directory.
      self.directory = os.getcwd()
      return super().translate_path(path)

    # Add COOP, COEP, CORP, and no-caching headers
    def end_headers(self):
      self.send_header('Accept-Ranges', 'bytes')
      self.send_header('Access-Control-Allow-Origin', '*')
      self.send_header('Cross-Origin-Opener-Policy', 'same-origin')
      self.send_header('Cross-Origin-Embedder-Policy', 'require-corp')
      self.send_header('Cross-Origin-Resource-Policy', 'cross-origin')

      self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate, private, max-age=0')
      self.send_header('Expires', '0')
      self.send_header('Pragma', 'no-cache')
      self.send_header('Vary', '*') # Safari insists on caching if this header is not present in addition to the above

      return SimpleHTTPRequestHandler.end_headers(self)

    def do_POST(self):  # noqa: DC04
      urlinfo = urlparse(self.path)
      query = parse_qs(urlinfo.query)
      content_length = int(self.headers['Content-Length'])
      post_data = self.rfile.read(content_length)
      if urlinfo.path == '/log':
        # Logging reported by reportStdoutToServer / reportStderrToServer.
        #
        # To automatically capture stderr/stdout message from browser tests, modify
        # `captureStdoutStderr` in `test/browser_reporting.js`.
        filename = query['file'][0]
        print(f"[client {filename}: '{post_data.decode()}']")
        self.send_response(200)
        self.end_headers()
      elif urlinfo.path == '/upload':
        filename = query['file'][0]
        print(f'do_POST: got file: {filename}')
        create_file(filename, post_data, binary=True)
        self.send_response(200)
        self.end_headers()
      elif urlinfo.path.startswith('/status/'):
        code_str = urlinfo.path[len('/status/'):]
        code = int(code_str)
        if code in {301, 302, 303, 307, 308}:
          self.send_response(code)
          self.send_header('Location', '/status/200')
          self.end_headers()
        elif code == 200:
          self.send_response(200)
          self.send_header('Content-type', 'text/plain')
          self.end_headers()
          self.wfile.write(b'OK')
        else:
          self.send_error(400, f'Not implemented for {code}')
      else:
        print(f'do_POST: unexpected POST: {urlinfo}')

    def do_GET(self):
      info = urlparse(self.path)
      if info.path == '/run_harness':
        if common.EMTEST_VERBOSE:
          print('[server startup]')
        self.send_response(200)
        self.send_header('Content-type', 'text/html')
        self.end_headers()
        self.wfile.write(read_binary(test_file('browser_harness.html')))
      elif info.path.startswith('/status/'):
        code_str = info.path[len('/status/'):]
        code = int(code_str)
        if code in {301, 302, 303, 307, 308}:
          # Redirect to /status/200
          self.send_response(code)
          self.send_header('Location', '/status/200')
          self.end_headers()
        elif code == 200:
          self.send_response(200)
          self.send_header('Content-type', 'text/plain')
          self.end_headers()
          self.wfile.write(b'OK')
        else:
          self.send_error(400, f'Not implemented for {code}')
      elif 'report_' in self.path:
        # for debugging, tests may encode the result and their own url (window.location) as result|url
        if '|' in self.path:
          path, url = self.path.split('|', 1)
        else:
          path = self.path
          url = '?'
        if common.EMTEST_VERBOSE:
          print('[server response:', path, url, ']')
        if out_queue.empty():
          out_queue.put(path)
        else:
          # a badly-behaving test may send multiple xhrs with reported results; we just care
          # about the first (if we queued the others, they might be read as responses for
          # later tests, or maybe the test sends more than one in a racy manner).
          # we place 'None' in the queue here so that the outside knows something went wrong
          # (none is not a valid value otherwise; and we need the outside to know because if we
          # raise an error in here, it is just swallowed in python's webserver code - we want
          # the test to actually fail, which a webserver response can't do).
          out_queue.put(None)
          raise Exception(f'browser harness error, excessive response to server - test must be fixed! "{self.path}"')
        self.send_response(200)
        self.send_header('Content-type', 'text/plain')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(b'OK')

      elif info.path == '/check':
        # Only serve the harness page that was opened last, see wait_for_harness().
        is_current = info.query == BrowserCore.harness_query
        test = None
        if is_current:
          BrowserCore.harness_loaded.set()
          BrowserCore.request_log.on_poll()
          test = wait_for_test(info.query, self.connection)
          if not test and not is_connection_open(self.connection):
            return
        self.send_response(200)
        self.send_header('Content-type', 'text/html')
        self.end_headers()
        if test:
          # there is a new test ready to be served
          url, dir = test
          if common.EMTEST_VERBOSE:
            print('[queue command:', url, dir, ']')
          assert in_queue.empty(), 'should not be any blockage - one test runs at a time'
          assert out_queue.empty(), 'the single response from the last test was read'
          # tell the browser to load the test
          BrowserCore.request_log.on_command_sent()
          self.wfile.write(b'COMMAND:' + url.encode('utf-8'))
        else:
          # the browser must keep polling
          self.wfile.write(b'(wait)')
      else:
        # Use SimpleHTTPServer default file serving operation for GET.
        if common.EMTEST_VERBOSE:
          print('[simple HTTP serving:', unquote_plus(self.path), ']')
        if self.headers.get('Range'):
          self.send_response(206)
          path = self.translate_path(self.path)
          data = read_binary(path)
          ctype = self.guess_type(path)
          self.send_header('Content-type', ctype)
          pieces = self.headers.get('Range').split('=')[1].split('-')
          start = int(pieces[0]) if pieces[0] else 0
          end = int(pieces[1]) if pieces[1] else len(data) - 1
          end = min(len(data) - 1, end)
          length = end - start + 1
          self.send_header('Content-Length', str(length))
          self.send_header('Content-Range', f'bytes {start}-{end}/{len(data)}')
          self.end_headers()
          self.wfile.write(data[start:end + 1])
        else:
          SimpleHTTPRequestHandler.do_GET(self)

    def log_request(self, code=0, size=0):
      # don't log; too noisy
      pass

  # allows streaming compilation to work
  SimpleHTTPRequestHandler.extensions_map['.wasm'] = 'application/wasm'
  # Firefox browser security does not allow loading .mjs files if they
  # do not have the correct MIME type
  SimpleHTTPRequestHandler.extensions_map['.mjs'] = 'text/javascript'
  # On Windows Python reads the type of .js files from the registry, where other
  # programs may have changed it. Firefox does not run text/plain files in workers.
  SimpleHTTPRequestHandler.extensions_map['.js'] = 'text/javascript'

  class TestServer(ThreadingHTTPServer):
    # A page can request many files at once, e.g. the worker script of each
    # thread of a pthread pool. Python default accept queue is 5 connections,
    # but tests can request many more concurrently.
    request_queue_size = 128

  return TestServer(('localhost', port), TestServerHandler)


class HttpServerThread(threading.Thread):
  """A generic thread class to create and run an http server."""

  def __init__(self, server):
    super().__init__()
    self.server = server

  def stop(self):
    """Shuts down the server if it is running."""
    self.server.shutdown()
    # Also close the listening socket. Otherwise on Windows the server of the next test
    # suite can be opened at the same port, but the browser still connects to this one.
    self.server.server_close()

  def run(self):
    """Create a server instance and serve forever until stop() is called."""
    # Start the server's main loop (this blocks until shutdown() is called)
    self.server.serve_forever()


# How long the server holds on to a /check request of the test harness page when
# there is no test to run, in seconds. This lets the next test start immediately,
# without the page having to send requests at a fast rate.
HARNESS_POLL_DURATION = 1

# This will hold the ID for each worker process if running in parallel mode,
# otherwise None if running in non-parallel mode.
worker_id = None


def init_worker(counter, lock):
  """Initializer function for each worker.

  It acquires a lock, gets a unique ID from the shared counter,
  and stores it in a global variable specific to this worker process.
  """
  global worker_id
  with lock:
    # Get the next available ID
    worker_id = counter.value
    # Increment the counter for the next worker
    counter.value += 1


def get_cascaded_window_rect(index):
  left, top, right, bottom = (0, 40, 1920, 1000)
  width, height = (800, 600)
  step = 20
  # Wrap around so that the windows of many parallel workers stay on screen.
  x = left + (index * step) % (right - left - width)
  y = top + (index * step) % (bottom - top - height)
  return (x, y, width, height)


def move_browser_window(pid, x, y):
  """Utility function to move the top-level window.

  Move the windows owned by given process to (x,y) coordinate.
  Used to ensure each browser window has some visible area.
  """
  import win32con
  import win32gui
  import win32process

  def enum_windows_callback(hwnd, _unused):
    _, win_pid = win32process.GetWindowThreadProcessId(hwnd)
    if win_pid == pid and win32gui.IsWindowVisible(hwnd):
      # If the browser window is maximized, it won't react to MoveWindow, so
      # un-maximize the window first to show it in windowed mode.
      if win32gui.GetWindowPlacement(hwnd)[1] == win32con.SW_SHOWMAXIMIZED:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)

      # Then cascade the window, but also resize the window size to cover a
      # smaller area of the desktop, in case the original size was full screen.
      win32gui.MoveWindow(hwnd, x, y, 800, 600, True)
    return True

  win32gui.EnumWindows(enum_windows_callback, None)


def increment_suffix_number(str_with_maybe_suffix):
  match = re.match(r"^(.*?)(?:_(\d+))?$", str_with_maybe_suffix)
  if match:
    base, number = match.groups()
    if number:
      return f'{base}_{int(number) + 1}'

  return f'{str_with_maybe_suffix}_1'


class FileLock:
  """Implements a filesystem-based mutex.

  In additon the context manager returns an integer counter denoting how
  many times the lock has been locked before (during the current python test
  run instance)
  """

  def __init__(self, path):
    self.path = path
    self.counter = 0

  def __enter__(self):
    # Acquire the lock
    while True:
      try:
        self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        break
      except FileExistsError:
        time.sleep(0.1)
    # Return the locking count number
    try:
      self.counter = int(utils.read_file(f'{self.path}_counter'))
    except Exception:
      pass
    return self.counter

  def __exit__(self, *a):
    # Increment locking count number before releasing the lock
    utils.write_file(f'{self.path}_counter', str(self.counter + 1))
    # And release the lock
    os.close(self.fd)
    try:
      os.remove(self.path)
    except Exception:
      pass # Another process has raced to acquire the lock, and will delete it.


class BrowserCore(RunnerCore):
  # note how many tests hang / do not send an output. if many of these
  # happen, likely something is broken and it is best to abort the test
  # suite early, as otherwise we will wait for the timeout on every
  # single test (hundreds of minutes)
  MAX_UNRESPONSIVE_TESTS = 10
  BROWSER_TIMEOUT = int(os.getenv('EMTEST_TIMEOUT', '60'))
  # How long to wait for a launched browser to load the test harness page, before
  # opening the page again.
  BROWSER_LAUNCH_TIMEOUT = 30

  unresponsive_tests = 0
  # The test that found out that the browser does not start at all, if any.
  browser_start_failure = None
  num_tests_ran = 0
  # The contents of report_result.o for each set of flags that it was built with.
  report_result_objects: dict[tuple[str, ...], bytes] = {}
  # Set once the most recently launched browser has loaded the test harness page.
  harness_loaded = threading.Event()
  # The query string of the test harness page that was opened last.
  harness_query = ''
  # The requests that the browser has sent during the current test.
  request_log = RequestLog()
  # How many times the test harness page has been opened.
  harness_open_count = 0

  def __init__(self, *args, **kwargs):
    self.capture_stdio = EMTEST_CAPTURE_STDIO
    super().__init__(*args, **kwargs)

  @classmethod
  def browser_terminate(cls):
    terminate_list_of_processes(cls.browser_procs)

  @classmethod
  def get_harness_url(cls):
    """Return a URL to open the test harness page with.

    The URL is different each time, so that the server can tell the page that was
    opened last apart from the earlier ones.
    """
    BrowserCore.harness_open_count += 1
    return f'{cls.HARNESS_URL}?{BrowserCore.harness_open_count}'

  @classmethod
  def browser_restart(cls):
    # Kill existing browser
    assert has_browser()
    logger.info('Restarting browser process')
    cls.browser_terminate()
    cls.browser_open(cls.get_harness_url())
    BrowserCore.num_tests_ran = 0

  @classmethod
  def wait_for_harness(cls):
    """Wait until the browser has loaded the test harness page.

    Returns False if the browser does not start at all, e.g. because the desktop
    session has crashed.

    Browsers occasionally launch without ever loading the page that they were
    given on the command line (seen with Chrome 123 on Windows when the system is
    busy). Open the page again if that happens, or otherwise the next test would
    time out.
    """
    # Wait longer after each attempt, in case that the system is just slow.
    for attempt in range(3):
      if cls.harness_loaded.wait(cls.BROWSER_LAUNCH_TIMEOUT * 2 ** attempt):
        return True
      if attempt == 2 and not any(is_process_running(proc) for proc in cls.browser_procs):
        return False
      # Only warn if opening the page again did not help either.
      log = logger.warning if attempt else logger.info
      log('The browser did not load the test harness page, opening it again.')
      if is_chrome():
        # Launching Chrome again with the same data directory opens a new tab in
        # the browser that is already running.
        url = cls.get_harness_url()
        BrowserCore.harness_query = urlparse(url).query
        subprocess.Popen(cls.browser_args + get_browser_config().open_url_args(url))
      else:
        cls.browser_restart()
    return True

  @staticmethod
  def get_launch_env(config):
    """Return the environment to launch the browser in, or None for the current one."""
    return config.launch_env() if hasattr(config, 'launch_env') else None

  @classmethod
  def browser_open(cls, url):
    assert has_browser()
    BrowserCore.harness_query = urlparse(url).query
    BrowserCore.harness_loaded.clear()
    browser_args = EMTEST_BROWSER
    parallel_harness = worker_id is not None

    config = get_browser_config()
    if not config and EMTEST_BROWSER_AUTO_CONFIG:
      exit_with_error(f'EMTEST_BROWSER_AUTO_CONFIG only currently works with firefox, chrome and safari. EMTEST_BROWSER was "{EMTEST_BROWSER}"')

    # Prepare the browser data directory, if it uses one.
    if EMTEST_BROWSER_AUTO_CONFIG and config and hasattr(config, 'data_dir_flag'):
      logger.info('Using default CI configuration.')
      browser_data_dir = DEFAULT_BROWSER_DATA_DIR
      if parallel_harness:
        # Running in parallel mode, give each browser its own profile dir.
        browser_data_dir += '-' + str(worker_id)

      # Delete old browser data directory.
      if WINDOWS:
        # If we cannot (the data dir is in use on Windows), switch to another dir.
        while not force_delete_dir(browser_data_dir):
          browser_data_dir = increment_suffix_number(browser_data_dir)
      else:
        force_delete_dir(browser_data_dir)

      # Recreate the new data directory.
      os.mkdir(browser_data_dir)

      if WINDOWS:
        # Escape directory delimiter backslashes for shlex.split.
        browser_data_dir = browser_data_dir.replace('\\', '\\\\')
      config.configure(browser_data_dir)
      browser_args += f' {config.data_dir_flag}"{browser_data_dir}"'

    # To work around Chrome bug https://issues.chromium.org/issues/590631905,
    # spawn browsers in cascaded window order in parallel runs so that each window
    # is visible.
    if EMTEST_BROWSER_AUTO_CONFIG and parallel_harness and not EMTEST_HEADLESS and hasattr(config, 'window_rect_flags'):
      browser_args += ' ' + config.window_rect_flags(*get_cascaded_window_rect(worker_id))

    browser_args = shlex.split(browser_args)
    if hasattr(config, 'launch_prefix'):
      browser_args = list(config.launch_prefix) + browser_args

    cls.browser_args = browser_args
    logger.info(f'Launching browser: {browser_args}')

    if (WINDOWS and is_firefox()) or is_safari():
      cls.launch_browser_harness_with_proc_snapshot_workaround(parallel_harness, config, browser_args, url)
    else:
      cls.browser_procs = [subprocess.Popen(browser_args + config.open_url_args(url), env=cls.get_launch_env(config))]

  @classmethod
  def launch_browser_harness_with_proc_snapshot_workaround(cls, parallel_harness, config, browser_args, url):
    """Launch a browser using before-after subprocess snapshotting.

    Dedicated function for launching browser harness in scenarios where
    we need to identify the launched browser processes via a before-after
    subprocess snapshotting delta workaround.
    """
    # In order for this to work, each browser needs to be launched one at a time
    # so that we know which process belongs to which browser.
    with FileLock(browser_spawn_lock_filename) as count:
      # Take a snapshot before spawning the browser to find which processes
      # existed before launching the browser.
      if parallel_harness or is_safari():
        procs_before = list_processes_by_name(config.executable_name)

      # Browser launch
      cls.browser_procs = [subprocess.Popen(browser_args + config.open_url_args(url), env=cls.get_launch_env(config))]

      # Give the browser time to spawn its subprocesses. Use an increasing
      # timeout as a crude way to account for system load.
      if parallel_harness or is_safari():
        time.sleep(min(5 + count * 0.3, 10))
        procs_after = list_processes_by_name(config.executable_name)

        # Take a snapshot again to find which processes exist after launching
        # the browser. Then the newly launched browser processes are determined
        # by the delta before->after.
        cls.browser_procs += list(set(procs_after).difference(set(procs_before)))
        if len(cls.browser_procs) == 0:
          exit_with_error('Could not detect the launched browser subprocesses. The test harness will not be able to close the browser after testing is done, so aborting the test run here.')

      # Firefox on Windows quirk:
      # Make sure that each browser window is visible on the desktop. Otherwise
      # browser might decide that the tab is backgrounded, and not load a test,
      # or it might not tick rAF()s forward, causing tests to hang.
      if WINDOWS and parallel_harness and not EMTEST_HEADLESS:
        # Wrap window positions on a Full HD desktop area modulo primes.
        for proc in cls.browser_procs:
          move_browser_window(proc.pid, (300 + count * 47) % 1901, (10 + count * 37) % 997)

  @classmethod
  def setUpClass(cls):
    super().setUpClass()
    cls.PORT = 8888 + (0 if worker_id is None else worker_id)
    cls.SERVER_URL = f'http://localhost:{cls.PORT}'
    cls.HARNESS_URL = f'{cls.SERVER_URL}/run_harness'

    if not has_browser() or EMTEST_BROWSER == 'node':
      errlog(f'[Skipping browser launch (EMTEST_BROWSER={EMTEST_BROWSER})]')
      return

    cls.harness_in_queue = queue.Queue()
    cls.harness_out_queue = queue.Queue()
    cls.harness_server = HttpServerThread(make_test_server(cls.harness_in_queue, cls.harness_out_queue, cls.PORT))
    cls.harness_server.start()

    errlog(f'[Browser harness server on thread {cls.harness_server.name}]')
    cls.browser_open(cls.get_harness_url())

  @classmethod
  def tearDownClass(cls):
    super().tearDownClass()
    if not has_browser() or EMTEST_BROWSER == 'node':
      return
    cls.harness_server.stop()
    cls.harness_server.join()
    cls.browser_terminate()

    if WINDOWS:
      # On Windows, shutil.rmtree() in tearDown() raises this exception if we do not wait a bit:
      # WindowsError: [Error 32] The process cannot access the file because it is being used by another process.
      time.sleep(0.1)

  def setUp(self):
    super().setUp()
    self.has_opened_page = False

  def is_browser_test(self):
    return True

  def add_browser_reporting(self):
    contents = read_file(test_file('browser_reporting.js'))
    create_file('browser_reporting.js', contents)

  def check_browser_feature(self, env_var, feature, message):
    skip = browser_should_skip_feature(env_var, feature)
    if skip == 'error':
      self.fail(f'{message} (run with {env_var}=1 or EMTEST_AUTOSKIP=1 to skip)')
    elif skip:
      self.skipTest(message)

  def assert_out_queue_empty(self, who):
    if not self.harness_out_queue.empty():
      responses = []
      while not self.harness_out_queue.empty():
        responses += [self.harness_out_queue.get()]
      responses_str = '\n'.join(responses)
      raise Exception(f'excessive responses from {who}: {responses_str}')

  # @param extra_tries: how many more times to try this test, if it fails. browser tests have
  #                     many more causes of flakiness (in particular, they do not run
  #                     synchronously, so we have a timeout, which can be hit if the VM
  #                     we run on stalls temporarily).
  def run_browser(self, html_file, expected=None, message=None, timeout=None, extra_tries=None):
    if not has_browser():
      return
    assert '?' not in html_file, 'URL params not supported'
    if extra_tries is None:
      extra_tries = common.EMTEST_RETRY_FLAKY if self.flaky else 0
    url = html_file
    if self.capture_stdio:
      url += '?capture_stdio'
    if self.skip_exec:
      self.skipTest('skipping test execution: ' + self.skip_exec)
    if BrowserCore.unresponsive_tests >= BrowserCore.MAX_UNRESPONSIVE_TESTS:
      self.skipTest('too many unresponsive tests, skipping remaining tests')
    if BrowserCore.browser_start_failure == self.id():
      self.fail('The browser does not start')
    elif BrowserCore.browser_start_failure:
      self.skipTest('the browser does not start, skipping remaining tests')

    # Restarting the browser deletes its data directory, so only do it between
    # tests. Tests that open several pages may store data in one page and expect to
    # find it in the next.
    restart_every = restart_browser_every_n_tests()
    if restart_every and BrowserCore.num_tests_ran >= restart_every and not self.has_opened_page:
      logger.warning(f'[EMTEST_RESTART_BROWSER_EVERY_N_TESTS={restart_every} workaround: restarting browser]')
      self.browser_restart()
    elif self.num_failed_attempts >= 2 and not self.has_opened_page:
      # The browser itself may be broken. E.g. Firefox on Linux tests the graphics driver
      # when it starts. If that fails (seen when the system is busy), Firefox does not
      # support WebGL until it is restarted.
      logger.info('The test has failed repeatedly, trying again in a new browser.')
      self.browser_restart()
    BrowserCore.num_tests_ran += 1
    self.has_opened_page = True

    if not self.wait_for_harness():
      # Do not wait for the browser again in the remaining tests. Only this test fails,
      # also if it is tried again.
      BrowserCore.browser_start_failure = self.id()
      self.fail('The browser does not start')
    self.assert_out_queue_empty('previous test')
    if common.EMTEST_VERBOSE:
      print('[browser launch:', html_file, ']')
    assert not (message and expected), 'run_browser expects `expected` or `message`, but not both'

    if expected is not None:
      try:
        self.request_log.start_test()
        self.harness_in_queue.put((
          f'http://localhost:{self.PORT}/{url}',
          self.get_dir(),
        ))
        if timeout is None:
          timeout = self.BROWSER_TIMEOUT
        try:
          output = self.harness_out_queue.get(block=True, timeout=timeout)
        except queue.Empty:
          BrowserCore.unresponsive_tests += 1
          print(f'[unresponsive test: {self.id()} total unresponsive={BrowserCore.unresponsive_tests}]\n'
                + self.request_log.get_report(self.browser_procs), flush=True)
          self.browser_restart()
          # Rather than fail the test here, let fail on the `assertContained` so
          # that the test can be retried via `extra_tries`
          output = '[no http server activity]'
        if output is None:
          # the browser harness reported an error already, and sent a None to tell
          # us to also fail the test
          self.fail('browser harness error')
        output = unquote(output)
        if output.startswith('/report_result?skipped:'):
          self.skipTest(unquote(output[len('/report_result?skipped:'):]).strip())
        else:
          # verify the result, and try again if we should do so
          try:
            self.assertContained(expected, output)
          except self.failureException as e:
            if 'out of memory' in output.lower():
              # The memory of the earlier test pages may not have been freed yet. E.g.
              # Chrome on Linux limits each tab to 32GB, which only fits a few of the 4GB
              # tests. Start from a new browser, or otherwise retrying would fail as well.
              self.browser_restart()
            if extra_tries > 0:
              record_flaky_test(self.id(), common.EMTEST_RETRY_FLAKY - extra_tries, common.EMTEST_RETRY_FLAKY, e)
              if not self.capture_stdio:
                print('[enabling stdio/stderr reporting]')
                self.capture_stdio = True
              return self.run_browser(html_file, expected, message, timeout, extra_tries - 1)
            else:
              raise e
      finally:
        time.sleep(0.1) # see comment about Windows above
      self.assert_out_queue_empty('this test')
    else:
      webbrowser.open_new(os.path.abspath(html_file))
      print('A web browser window should have opened a page containing the results of a part of this test.')
      print('You need to manually look at the page to see that it works ok: ' + message)
      print('(sleeping for a bit to keep the directory alive for the web browser..)')
      time.sleep(5)
      print('(moving on..)')

  def build_report_result(self, cflags):
    """Compile report_result.c to report_result.o in the current directory.

    Most tests build this file with the same few sets of flags, so reuse the
    object files that were built by the previous tests in this process.
    """
    key = tuple(cflags)
    if key not in self.report_result_objects:
      self.run_process([EMCC, '-c', '-I' + TEST_ROOT, test_file('report_result.c')] + cflags)
      self.report_result_objects[key] = read_binary('report_result.o')
    utils.write_binary('report_result.o', self.report_result_objects[key])

  def compile_btest(self, filename, cflags, reporting=Reporting.FULL):
    # Avoid modifying the caller's list in place so we don't accumulate duplicate flags on retry.
    cflags = list(cflags)
    # Inject support code for reporting results. This adds an include a header so testcases can
    # use REPORT_RESULT, and also adds a cpp file to be compiled alongside the testcase, which
    # contains the implementation of REPORT_RESULT (we can't just include that implementation in
    # the header as there may be multiple files being compiled here).
    if reporting != Reporting.NONE:
      # For basic reporting we inject JS helper functions to report result back to server.
      self.add_browser_reporting()
      cflags += ['--pre-js', 'browser_reporting.js']
      if reporting == Reporting.FULL:
        # If C reporting (i.e. the REPORT_RESULT macro) is required we
        # also include report_result.c and force-include report_result.h
        self.build_report_result(self.get_cflags(compile_only=True) + (['-fPIC'] if '-fPIC' in cflags else []))
        cflags += ['report_result.o', '-include', test_file('report_result.h')]
    if EMTEST_BROWSER == 'node':
      cflags.append('-DEMTEST_NODE')
    filename = maybe_test_file(filename)
    # Minifying HTML is slow, and it is tested in the `other` suite.
    if not any('MINIFY_HTML' in f for f in cflags):
      cflags.append('-sMINIFY_HTML=0')
    self.run_process([compiler_for(filename), filename] + self.get_cflags() + cflags)
    # Remove the file since some tests have assertions for how many files are in
    # the output directory.
    utils.delete_file('browser_reporting.js')

  def run_browser_with_args(self, js_file, args, assert_returncode=0):
    """Run a JS file in a page, passing it the given command line arguments.

    This allows tests to build a program only once, and to then run it several
    times. The program is expected to be built with compile_btest(), using
    `-sEXIT_RUNTIME` and `Reporting.JS_ONLY`.
    """
    html_file = '_'.join([utils.unsuffixed(js_file), *args]) + '.html'
    create_file(html_file, f'''
      <canvas id="canvas"></canvas>
      <script>
        var Module = {{
          canvas: document.getElementById('canvas'),
          arguments: {json.dumps(args)},
        }};
      </script>
      <script src="{js_file}"></script>
      ''')
    self.run_browser(html_file, f'/report_result?exit:{assert_returncode}')

  def btest_exit(self, filename, assert_returncode=0, *args, **kwargs):
    """Special case of `btest` that reports its result solely via exiting with a given result code.

    In this case we set EXIT_RUNTIME and we don't need to provide the
    REPORT_RESULT macro to the C code.
    """
    self.set_setting('EXIT_RUNTIME')
    assert 'reporting' not in kwargs
    assert 'expected' not in kwargs
    kwargs['reporting'] = Reporting.JS_ONLY
    kwargs['expected'] = f'exit:{assert_returncode}'
    return self.btest(filename, *args, **kwargs)

  def btest(self, filename, expected=None,
            post_build=None,
            cflags=None,
            timeout=None,
            reporting=Reporting.FULL,
            run_in_worker=False,
            output_basename='test'):
    assert expected, 'a btest must have an expected output'
    if cflags is None:
      cflags = []
    cflags = cflags.copy()
    filename = find_browser_test_file(filename)
    if run_in_worker:
      outfile = output_basename + '.js'
    else:
      outfile = output_basename + '.html'
    cflags += ['-o', outfile]
    # print('cflags:', cflags)
    utils.delete_file(outfile)
    self.compile_btest(filename, cflags, reporting=reporting)
    self.assertExists(outfile)
    if post_build:
      post_build()
    if not isinstance(expected, list):
      expected = [expected]
    if EMTEST_BROWSER == 'node':
      output = self.run_js(f'{output_basename}.js')
      self.assertContained('RESULT: ' + expected[0], output)
    else:
      html_file = outfile
      if run_in_worker:
        create_file('run_worker.html', f'''\
          <script>
            new Worker('{output_basename}.js');
          </script>
          ''')
        html_file = 'run_worker.html'
      self.run_browser(html_file, expected=['/report_result?' + e for e in expected], timeout=timeout)
