/*
 * Atlas annotation exercise: browser client.
 *
 * Security/protocol notes
 *  - Only the Supabase project URL and the publishable (anon) key are used here.
 *  - All data come from the annotation_* RPCs, which return only the signed-in
 *    annotator's current item; the server enforces Q1-before-Q2, immutability,
 *    queue order and candidate validity. This file never decides correctness.
 *  - All study text is inserted with textContent (never innerHTML).
 *  - The page advances only after the server confirms a save. Failed saves keep
 *    the selected answer so the annotator can retry; retries are idempotent.
 *  - No demo fallback: a production configuration error is shown as an error.
 */
(function () {
  'use strict';

  var UI_VERSION = 'atlas-annotation-ui/1.1.0';  // 1.1.0: instructions above the item; URL may be opened
  var RPC_TIMEOUT_MS = 20000;
  var STUDY_ID_RE = /^[a-z0-9][a-z0-9_-]{2,63}$/;
  var LOCAL_HOSTS = ['localhost', '127.0.0.1', '[::1]'];

  // Refuse to run inside a frame (clickjacking protection; GitHub Pages cannot send headers).
  if (window.top !== window.self) {
    document.documentElement.textContent = '';
    return;
  }

  var $ = function (id) { return document.getElementById(id); };
  var VIEWS = ['view-loading', 'view-config-error', 'view-login', 'view-set-password', 'view-task', 'view-done'];
  var state = {
    cfg: null,
    client: null,
    task: null,
    busy: false,
    pending: null,        // {assignment_id, stage, value}: unsaved selection kept in memory only
    userSignedOut: false,
    signedInEmail: null,
    started: false
  };

  var MESSAGES = {
    not_enrolled: 'Your account is not enrolled in this study. Please contact the study team.',
    annotator_inactive: 'Your access to this study is currently paused. Please contact the study team.',
    study_not_open: 'This study is not open for annotation at the moment.',
    q1_conflict: 'A different answer to this question had already been saved (perhaps in another window). The saved answer is kept and cannot be changed.',
    q2_conflict: 'A different answer to this question had already been saved (perhaps in another window). The saved answer is kept and cannot be changed.',
    out_of_order: 'This item is no longer the current one (perhaps it was answered in another window). The current item has been loaded.',
    q1_required: 'The first question for this item has not been saved yet. The item has been reloaded.',
    assignment_not_found: 'This item could not be found for your account. The current item has been reloaded.',
    invalid_candidate: 'That option is not valid for this item. Please choose again.',
    invalid_exception_code: 'That option is not valid for this item. Please choose again.',
    answer_required: 'Please choose an answer before saving.'
  };
  var RESYNC_CODES = ['q1_conflict', 'q2_conflict', 'out_of_order', 'q1_required', 'assignment_not_found',
    'invalid_candidate', 'invalid_exception_code'];
  var FATAL_CODES = ['not_enrolled', 'annotator_inactive', 'study_not_open'];

  // ---------------------------------------------------------------- UI helpers
  function show(view) {
    VIEWS.forEach(function (id) { $(id).hidden = id !== view; });
    $('session-bar').hidden = !(state.signedInEmail && (view === 'view-task' || view === 'view-done'));
  }
  function setStatus(text) { $('status').textContent = text || ''; }
  function showError(text, offerReload) {
    $('alert-text').textContent = text || '';
    $('alert').hidden = !text;
    $('alert-reload').hidden = !offerReload;
  }
  function focusEl(el) { if (el) { el.focus({ preventScroll: false }); } }
  function clear(el) { while (el.firstChild) { el.removeChild(el.firstChild); } }

  function setBusy(busy) {
    state.busy = busy;
    ['q1-form', 'q2-form'].forEach(function (id) {
      var form = $(id);
      form.setAttribute('aria-busy', busy ? 'true' : 'false');
      Array.prototype.forEach.call(form.querySelectorAll('input, button'), function (el) {
        if (busy) { el.disabled = true; }
      });
    });
    if (!busy) {
      Array.prototype.forEach.call(document.querySelectorAll('#q1-form input, #q2-form input'), function (el) {
        el.disabled = false;
      });
      updateSubmitEnabled('q1');
      updateSubmitEnabled('q2');
    }
  }

  function updateSubmitEnabled(stage) {
    var form = $(stage + '-form');
    var checked = form.querySelector('input[name="' + stage + '"]:checked');
    $(stage + '-submit').disabled = state.busy || !checked;
  }

  // ---------------------------------------------------------------- configuration
  function validateConfig(c) {
    var problems = [];
    if (!c || typeof c !== 'object') {
      return ['The annotation service has not been configured (annotation/annotation-config.js).'];
    }
    var pageLocal = LOCAL_HOSTS.indexOf(location.hostname) >= 0;
    if (location.protocol === 'file:') { problems.push('Open this page through a web server, not as a file.'); }
    var url = null;
    try { url = new URL(c.supabaseUrl); } catch (e) { problems.push('The Supabase project URL is missing or invalid.'); }
    if (url) {
      var apiLocal = LOCAL_HOSTS.indexOf(url.hostname) >= 0;
      if (url.protocol !== 'https:' && !(apiLocal && url.protocol === 'http:')) {
        problems.push('The Supabase project URL must use HTTPS.');
      }
      if (apiLocal && !pageLocal) { problems.push('This page is configured for a local test server.'); }
    }
    var key = typeof c.supabasePublishableKey === 'string' ? c.supabasePublishableKey : '';
    if (!key) { problems.push('The Supabase publishable key is missing.'); }
    if (/^sb_secret_/.test(key) || jwtRole(key) === 'service_role') {
      problems.push('A secret/service-role key must never be used in a web page. Rotate it now and use the publishable key.');
    }
    if (!STUDY_ID_RE.test(c.studyId || '')) { problems.push('The study ID is missing or invalid.'); }
    if (['production', 'local-demo', 'local-supabase'].indexOf(c.environment) < 0) {
      problems.push('Unknown environment setting.');
    }
    if (c.environment !== 'production' && !pageLocal) {
      problems.push('A local/demo configuration cannot be used on a public website.');
    }
    if (!window.supabase || typeof window.supabase.createClient !== 'function') {
      problems.push('The Supabase client library failed to load.');
    }
    return problems;
  }

  function jwtRole(token) {
    var parts = String(token).split('.');
    if (parts.length !== 3) { return null; }
    try {
      var json = atob(parts[1].replace(/-/g, '+').replace(/_/g, '/'));
      return JSON.parse(json).role || null;
    } catch (e) { return null; }
  }

  function fetchWithTimeout(input, init) {
    init = init || {};
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, RPC_TIMEOUT_MS);
    if (init.signal) {
      if (init.signal.aborted) { ctrl.abort(); } else { init.signal.addEventListener('abort', function () { ctrl.abort(); }); }
    }
    var opts = Object.assign({}, init, { signal: ctrl.signal });
    return fetch(input, opts).finally(function () { clearTimeout(timer); });
  }

  // ---------------------------------------------------------------- RPC layer
  function classify(error, status) {
    var code = (error && error.code) || '';
    var message = (error && error.message) || '';
    if (status === 0 || /Failed to fetch|NetworkError|Load failed|AbortError|network/i.test(message) && !code) {
      return { kind: 'network', code: 'network', message: message };
    }
    if (code === 'PGRST301' || code === 'PGRST303' || message === 'not_authenticated' || status === 401) {
      return { kind: 'auth', code: code || 'auth', message: message };
    }
    if (FATAL_CODES.indexOf(message) >= 0) { return { kind: 'fatal', code: message, message: message }; }
    if (code === 'P0001') { return { kind: 'protocol', code: message, message: message }; }
    if (status >= 500 || status === 0) { return { kind: 'network', code: 'server', message: message }; }
    return { kind: 'server', code: code || 'unknown', message: message };
  }

  function rpc(fn, args, retried) {
    return state.client.rpc(fn, args).then(function (res) {
      if (!res.error) { return res.data; }
      var err = classify(res.error, res.status);
      if (err.kind === 'auth' && !retried) {
        return state.client.auth.refreshSession().then(function (r) {
          if (!r.error && r.data && r.data.session) { return rpc(fn, args, true); }
          throw { kind: 'session', code: 'session_expired' };
        });
      }
      if (err.kind === 'auth') { throw { kind: 'session', code: 'session_expired' }; }
      throw err;
    }, function (e) {
      throw { kind: 'network', code: 'network', message: String(e && e.message || e) };
    });
  }

  // ---------------------------------------------------------------- task flow
  function loadTask(opts) {
    opts = opts || {};
    setStatus('Loading your current item…');
    return rpc('annotation_get_task', { p_study_id: state.cfg.studyId }).then(function (task) {
      setStatus(opts.status || '');
      renderTask(task, opts);
    }).catch(function (err) { handleError(err, 'load'); });
  }

  function renderProgress(task) {
    var p = task.progress || { total: 0, completed: 0 };
    var total = p.total || 0;
    var done = p.completed || 0;
    var text = task.position ? 'Item ' + task.position + ' of ' + total + ' · ' + done + ' completed'
      : done + ' of ' + total + ' items completed';
    $('progress-text').textContent = text;
    var bar = $('progress');
    bar.setAttribute('aria-valuemax', String(total));
    bar.setAttribute('aria-valuenow', String(done));
    bar.setAttribute('aria-valuetext', done + ' of ' + total + ' items completed');
    $('progress-bar').style.width = (total ? Math.round(100 * done / total) : 0) + '%';
  }

  function renderItem(item) {
    $('item-year').textContent = String(item.year);
    $('item-url').textContent = item.url;
    $('item-cc').textContent = item.cc_address;
    $('item-summary').textContent = item.summary;
  }

  function makeChoice(name, value, text, idx) {
    var label = document.createElement('label');
    label.className = 'choice';
    var input = document.createElement('input');
    input.type = 'radio';
    input.name = name;
    input.value = value;
    input.required = true;
    input.id = name + '-opt-' + idx;
    var span = document.createElement('span');
    span.textContent = text;
    label.appendChild(input);
    label.appendChild(document.createTextNode(' '));
    label.appendChild(span);
    return label;
  }

  function renderTask(task, opts) {
    var previous = state.task;
    state.task = task;
    if (task.stage === 'complete' || task.stage === 'closed') {
      renderProgress(task);
      state.pending = null;
      $('done-heading').textContent = task.stage === 'complete' ? 'All assigned items are complete' : 'This study is closed';
      $('done-text').textContent = task.stage === 'complete'
        ? 'Thank you. All ' + (task.progress && task.progress.total || 0) + ' of your items have been saved. You can now sign out.'
        : 'The study is no longer accepting answers. Thank you for your participation.';
      if ((task.progress && task.progress.total) === 0) {
        $('done-heading').textContent = 'No items assigned';
        $('done-text').textContent = 'There are no items assigned to your account at the moment.';
      }
      show('view-done');
      focusEl($('done-heading'));
      return;
    }
    renderProgress(task);
    renderItem(task.item);
    var q1 = $('q1-form');
    var q2 = $('q2-form');
    var pending = state.pending && state.pending.assignment_id === task.assignment_id &&
      state.pending.stage === task.stage ? state.pending : null;

    if (task.stage === 'q1') {
      $('q1-legend').textContent = task.study.q1_text;
      $('q1-label').textContent = task.atlas_label;
      Array.prototype.forEach.call(q1.querySelectorAll('input[name="q1"]'), function (el) {
        el.checked = !!pending && el.value === pending.value;
      });
      q1.hidden = false;
      q2.hidden = true;
      updateSubmitEnabled('q1');
    } else if (task.stage === 'q2') {
      $('q2-legend').textContent = task.study.q2_text;
      var opts2 = $('q2-options');
      var exc = $('q2-exceptions');
      clear(opts2);
      clear(exc);
      (task.candidates || []).forEach(function (c, i) {
        opts2.appendChild(makeChoice('q2', 'label:' + c.label_id, c.label, i));
      });
      (task.exception_options || []).forEach(function (o, i) {
        exc.appendChild(makeChoice('q2', 'exception:' + o.code, o.label, 'x' + i));
      });
      $('q2-exceptions-wrap').hidden = !(task.exception_options && task.exception_options.length);
      if (pending) {
        Array.prototype.forEach.call(q2.querySelectorAll('input[name="q2"]'), function (el) {
          el.checked = el.value === pending.value;
        });
      }
      q1.hidden = true;
      q2.hidden = false;
      updateSubmitEnabled('q2');
    } else {
      showError('Unexpected response from the server. Please reload the page.', false);
      return;
    }
    show('view-task');
    var changed = !previous || previous.assignment_id !== task.assignment_id || previous.stage !== task.stage;
    if (changed || (opts && opts.focus)) {
      var target = task.stage === 'q1' ? $('item-heading') : $('q2-legend').closest('form').querySelector('input');
      if (!previous) {
        // First item after loading or signing in: keep the open instructions in view.
        target.focus({ preventScroll: true });
        window.scrollTo(0, 0);
      } else {
        focusEl(target);
      }
    }
  }

  function submitStage(stage, ev) {
    ev.preventDefault();
    if (state.busy || !state.task || state.task.stage !== stage) { return; }
    var form = $(stage + '-form');
    var choice = form.querySelector('input[name="' + stage + '"]:checked');
    if (!choice) { showError(MESSAGES.answer_required, false); return; }
    var assignmentId = state.task.assignment_id;
    state.pending = { assignment_id: assignmentId, stage: stage, value: choice.value };
    var fn, args;
    if (stage === 'q1') {
      fn = 'annotation_submit_q1';
      args = { p_assignment_id: assignmentId, p_accept: choice.value === 'yes', p_ui_version: UI_VERSION };
    } else {
      var isLabel = choice.value.indexOf('label:') === 0;
      fn = 'annotation_submit_q2';
      args = { p_assignment_id: assignmentId, p_ui_version: UI_VERSION };
      if (isLabel) { args.p_label_id = choice.value.slice(6); } else { args.p_exception_code = choice.value.slice(10); }
    }
    setBusy(true);
    showError('');
    setStatus('Saving your answer…');
    rpc(fn, args).then(function (res) {
      if (!res || res.assignment_id !== assignmentId) {
        throw { kind: 'server', code: 'unexpected_response' };
      }
      state.pending = null;
      var msg = res.result === 'already_saved' ? 'This answer had already been saved.' : 'Answer saved.';
      // Stay busy until the next stage/item is on screen (no double submission window).
      return loadTask({ status: msg }).then(function () { setBusy(false); });
    }, function (err) {
      setBusy(false);
      handleError(err, 'submit');
    });
  }

  function handleError(err, during) {
    err = err || { kind: 'server' };
    if (err.kind === 'session') {
      setStatus('');
      state.signedInEmail = null;
      showLogin('Your session has expired. Please sign in again. Answers that were saved are kept' +
        (state.pending ? '; your unsaved selection will be restored.' : '.'));
      return;
    }
    if (err.kind === 'fatal') {
      setStatus('');
      showError('', false);
      $('done-heading').textContent = 'Annotation not available';
      $('done-text').textContent = MESSAGES[err.code] || 'Please contact the study team.';
      show('view-done');
      return;
    }
    if (err.kind === 'protocol' && RESYNC_CODES.indexOf(err.code) >= 0) {
      if (err.code === 'invalid_candidate' || err.code === 'invalid_exception_code') { state.pending = null; }
      if (err.code === 'q1_conflict' || err.code === 'q2_conflict' || err.code === 'out_of_order') { state.pending = null; }
      showError(MESSAGES[err.code], false);
      loadTask({ focus: true });
      return;
    }
    if (err.kind === 'protocol' && MESSAGES[err.code]) {
      showError(MESSAGES[err.code], false);
      return;
    }
    setStatus('');
    if (during === 'submit') {
      showError('Your answer could not be saved' + (err.kind === 'network' ? ' because the connection to the server failed' : '') +
        '. Your selection is kept: please press “Save answer” again.', false);
    } else {
      showError('Your current item could not be loaded' + (err.kind === 'network' ? ' because the connection to the server failed' : '') +
        '. Your saved answers are safe.', true);
      if (!state.task) { show('view-task'); $('q1-form').hidden = true; $('q2-form').hidden = true; }
    }
  }

  // ---------------------------------------------------------------- auth flow
  function showLogin(message) {
    show('view-login');
    showError('', false);
    setStatus(message || '');
    $('login-submit').disabled = false;
  }

  function enterApp(session) {
    state.signedInEmail = session && session.user ? session.user.email : null;
    $('session-email').textContent = state.signedInEmail || '';
    show('view-loading');
    return loadTask({ focus: true });
  }

  function onLogin(ev) {
    ev.preventDefault();
    var email = $('login-email').value.trim();
    var password = $('login-password').value;
    if (!email || !password) { showError('Please enter your email address and password.', false); return; }
    $('login-submit').disabled = true;
    showError('', false);
    setStatus('Signing in…');
    state.userSignedOut = false;
    state.client.auth.signInWithPassword({ email: email, password: password }).then(function (res) {
      $('login-password').value = '';
      if (res.error || !res.data || !res.data.session) {
        $('login-submit').disabled = false;
        setStatus('');
        var status = res.error && res.error.status;
        showError(status && status < 500 && status !== 0
          ? 'Sign-in failed. Please check your email address and password.'
          : 'Sign-in failed because the service could not be reached. Please try again.', false);
        return;
      }
      return enterApp(res.data.session);
    }).catch(function () {
      $('login-submit').disabled = false;
      setStatus('');
      showError('Sign-in failed because the service could not be reached. Please try again.', false);
    });
  }

  function onReset(ev) {
    ev.preventDefault();
    var email = $('reset-email').value.trim();
    if (!email) { return; }
    $('reset-submit').disabled = true;
    state.client.auth.resetPasswordForEmail(email, { redirectTo: redirectUrl() }).then(function (res) {
      $('reset-submit').disabled = false;
      if (res.error && (!res.error.status || res.error.status >= 500)) {
        showError('The request could not be sent. Please try again later or contact the study team.', false);
        return;
      }
      setStatus('If an account exists for this address, a link to set a new password has been sent.');
    });
  }

  function onSetPassword(ev) {
    ev.preventDefault();
    var p1 = $('setpw-1').value;
    var p2 = $('setpw-2').value;
    if (p1.length < 10) { showError('Please choose a password of at least 10 characters.', false); return; }
    if (p1 !== p2) { showError('The two passwords do not match.', false); return; }
    $('setpw-submit').disabled = true;
    showError('', false);
    state.client.auth.updateUser({ password: p1 }).then(function (res) {
      $('setpw-submit').disabled = false;
      $('setpw-1').value = '';
      $('setpw-2').value = '';
      if (res.error) {
        showError('The password could not be saved: ' + (res.error.message || 'please try again') + '.', false);
        return;
      }
      setStatus('Password saved.');
      return state.client.auth.getSession().then(function (r) { return enterApp(r.data.session); });
    });
  }

  function onLogout() {
    state.userSignedOut = true;
    state.task = null;
    state.pending = null;
    state.signedInEmail = null;
    state.client.auth.signOut().then(function (res) {
      if (res && res.error) { return state.client.auth.signOut({ scope: 'local' }); }
    }).finally(function () {
      showLogin('You have signed out. Your saved answers are kept.');
      focusEl($('login-heading'));
    });
  }

  function redirectUrl() {
    return state.cfg.redirectUrl || (location.origin + location.pathname);
  }

  // ---------------------------------------------------------------- start-up
  function wireStaticUi() {
    $('nav-toggle').addEventListener('click', function () {
      var nav = $('navbarCollapse');
      var open = nav.classList.toggle('show');
      this.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    $('login-form').addEventListener('submit', onLogin);
    $('reset-form').addEventListener('submit', onReset);
    $('setpw-form').addEventListener('submit', onSetPassword);
    $('logout-btn').addEventListener('click', onLogout);
    $('alert-reload').addEventListener('click', function () { showError('', false); loadTask({ focus: true }); });
    $('forgot-toggle').addEventListener('click', function () {
      var form = $('reset-form');
      form.hidden = !form.hidden;
      this.setAttribute('aria-expanded', form.hidden ? 'false' : 'true');
      if (!form.hidden) { $('reset-email').value = $('login-email').value; focusEl($('reset-email')); }
    });
    $('q1-form').addEventListener('submit', function (ev) { submitStage('q1', ev); });
    $('q2-form').addEventListener('submit', function (ev) { submitStage('q2', ev); });
    $('q1-form').addEventListener('change', function () { updateSubmitEnabled('q1'); });
    $('q2-form').addEventListener('change', function () { updateSubmitEnabled('q2'); });
    wireInstructionsPreference();
  }

  // The instructions start open; if the annotator collapses them, remember that in this
  // browser (one localStorage key, no personal data; mentioned in the privacy notice).
  var INSTRUCTIONS_KEY = 'atlas-annotation.instructions';
  function wireInstructionsPreference() {
    var panel = $('instructions');
    try {
      if (window.localStorage.getItem(INSTRUCTIONS_KEY) === 'collapsed') { panel.open = false; }
    } catch (e) { /* storage blocked: keep the default */ }
    panel.addEventListener('toggle', function () {
      try {
        if (panel.open) { window.localStorage.removeItem(INSTRUCTIONS_KEY); }
        else { window.localStorage.setItem(INSTRUCTIONS_KEY, 'collapsed'); }
      } catch (e) { /* storage blocked: nothing to remember */ }
    });
  }

  function start() {
    wireStaticUi();
    var cfg = window.ATLAS_ANNOTATION_CONFIG;
    var problems = validateConfig(cfg);
    $('contact').textContent = (cfg && cfg.contactEmail) || '[study team contact to be confirmed]';
    if (problems.length) {
      $('config-error-text').textContent = problems.join(' ');
      show('view-config-error');
      return;
    }
    state.cfg = cfg;
    if (cfg.environment !== 'production') {
      var banner = $('env-banner');
      banner.textContent = cfg.environment === 'local-demo'
        ? 'FICTIONAL LOCAL DEMO – local emulator with fictional data only. Nothing here is real study data.'
        : 'LOCAL SUPABASE (development) – use fictional data only.';
      banner.hidden = false;
    }

    // Read invite/recovery information before supabase-js consumes the URL fragment.
    var hash = new URLSearchParams(location.hash.slice(1));
    var linkType = hash.get('type');
    var linkError = hash.get('error_description') || hash.get('error');
    if (linkError && history.replaceState) { history.replaceState(null, '', location.pathname + location.search); }

    state.client = window.supabase.createClient(cfg.supabaseUrl, cfg.supabasePublishableKey, {
      auth: { flowType: 'implicit', detectSessionInUrl: true, persistSession: true, autoRefreshToken: true },
      global: { fetch: fetchWithTimeout }
    });

    state.client.auth.onAuthStateChange(function (event) {
      // Do not call Supabase from inside this callback; defer instead.
      if (event === 'SIGNED_OUT' && state.started && !state.userSignedOut) {
        setTimeout(function () {
          state.signedInEmail = null;
          showLogin('Your session has ended. Please sign in again. Answers that were saved are kept.');
        }, 0);
      }
      if (event === 'PASSWORD_RECOVERY') { linkType = 'recovery'; }
    });

    state.client.auth.getSession().then(function (res) {
      state.started = true;
      var session = res.data && res.data.session;
      if (linkError) {
        showLogin('This link is invalid or has expired. Please use “Forgot your password” below or ask the study team for a new link.');
        return;
      }
      if (session && (linkType === 'invite' || linkType === 'recovery')) {
        state.signedInEmail = session.user && session.user.email;
        show('view-set-password');
        focusEl($('setpw-heading'));
        return;
      }
      if (session) { return enterApp(session); }
      showLogin('');
    }).catch(function () {
      showError('The annotation service could not be reached. Please try again later.', false);
      show('view-config-error');
      $('config-error-text').textContent = 'The annotation service could not be reached.';
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
}());
