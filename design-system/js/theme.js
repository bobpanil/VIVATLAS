/* Theme switching for the VIVATLAS design language.
 *
 * Three themes — light (the default), dark, oled — set as data-theme on
 * <html>, plus "auto" which follows the operating system.
 *
 * The inline snippet in the <head> matters more than this file: without it the
 * page paints light for a frame before the script runs, and a dark-theme user
 * gets a white flash on every navigation. See README.md.
 */
(function (global) {
    'use strict';

    var KEY = 'vivatlas-theme';
    var MODES = ['light', 'dark', 'oled', 'auto'];
    var mql = global.matchMedia ? global.matchMedia('(prefers-color-scheme: dark)') : null;

    function resolve(mode) {
        if (mode === 'auto') return (mql && mql.matches) ? 'dark' : 'light';
        return mode;
    }

    function apply(mode) {
        var root = document.documentElement;
        var theme = resolve(mode);
        // data-theme drives the CSS; data-thememode remembers what the user
        // actually chose, so an "auto" pick still shows as auto in the UI.
        if (theme === 'light') root.removeAttribute('data-theme');
        else root.setAttribute('data-theme', theme);
        root.setAttribute('data-thememode', mode);
    }

    function get() {
        try {
            var saved = global.localStorage.getItem(KEY);
            return MODES.indexOf(saved) >= 0 ? saved : 'auto';
        } catch (e) {
            // Private windows and blocked site data throw on access, not just
            // on write. Fall back rather than break the page.
            return 'auto';
        }
    }

    function set(mode) {
        if (MODES.indexOf(mode) < 0) return;
        try { global.localStorage.setItem(KEY, mode); } catch (e) { /* ignore */ }
        apply(mode);
    }

    function cycle() {
        var next = MODES[(MODES.indexOf(get()) + 1) % MODES.length];
        set(next);
        return next;
    }

    // Follow the OS while the choice is "auto".
    if (mql && mql.addEventListener) {
        mql.addEventListener('change', function () {
            if (get() === 'auto') apply('auto');
        });
    }

    apply(get());

    global.vivatlasTheme = { get: get, set: set, cycle: cycle, modes: MODES };
}(window));
