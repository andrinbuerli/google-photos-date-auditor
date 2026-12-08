// Shows the sign-in browser running on the remote machine (noVNC), with a Done button.
import RFB from './novnc/core/rfb.js';
import keysyms from './novnc/core/input/keysymdef.js';

const token = new URLSearchParams(location.search).get('token') || '';
const status = document.getElementById('status');
const done = document.getElementById('done');
const typer = document.getElementById('typer');
const text = document.getElementById('text');
let finished = false;

function say(message, isError = false) {
  status.textContent = message;
  status.classList.toggle('error', isError);
}

if (!token) {
  say('This link has no token. Copy the whole link from the terminal.', true);
} else {
  // The token stays out of the address bar and the history once it has been read.
  history.replaceState(null, '', '/');
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const url = `${scheme}://${location.host}/websockify?token=${encodeURIComponent(token)}`;
  const rfb = new RFB(document.getElementById('screen'), url);
  rfb.scaleViewport = true;
  rfb.focusOnClick = true;

  rfb.addEventListener('connect', () => {
    say('Sign in to Google Photos below. When your library shows, click Done.');
    done.disabled = false;
    rfb.focus();
  });
  rfb.addEventListener('disconnect', () => {
    done.disabled = true;
    if (finished) {
      say('Done. The terminal now reads your session; you can close this tab.');
    } else {
      say('The sign-in browser closed. Continue in the terminal; you can close this tab.');
    }
  });

  done.addEventListener('click', async () => {
    finished = true;
    done.disabled = true;
    say('Finishing…');
    try {
      const reply = await fetch(`/done?token=${encodeURIComponent(token)}`, { method: 'POST' });
      if (!reply.ok) throw new Error(String(reply.status));
    } catch (error) {
      finished = false;
      done.disabled = false;
      say(`Could not finish (${error.message}). Check the terminal.`, true);
    }
  });

  // Paste from a password manager: the text is typed as key presses into the remote browser.
  typer.addEventListener('submit', (event) => {
    event.preventDefault();
    for (const char of text.value) {
      rfb.sendKey(keysyms.lookup(char.codePointAt(0)), null);
    }
    text.value = '';
    rfb.focus();
  });
}
