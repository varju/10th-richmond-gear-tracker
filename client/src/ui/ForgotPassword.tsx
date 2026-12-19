import { type FormEvent, useState } from "react";
import { type Api, ApiError, Offline } from "../lib/api";
import { useKeyboardForm } from "./keyboardForm";

interface Props {
  api: Api;
  /** What was typed on the sign-in screen, so it need not be typed twice. */
  email: string;
  onBack: () => void;
}

/** Ask for a reset link by email (FR-USR-45). Needs a connection. */
export function ForgotPassword({ api, email: typed, onBack }: Props) {
  const [email, setEmail] = useState(typed);
  const [sentTo, setSentTo] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const form = useKeyboardForm();

  async function submit(event: FormEvent) {
    event.preventDefault();
    const to = email.trim();
    setBusy(true);
    setError(null);
    setSentTo(null);
    try {
      await api.forgotPassword(to);
      setSentTo(to);
    } catch (e) {
      if (e instanceof Offline) setError("No connection. Asking for a reset link needs one.");
      else if (e instanceof ApiError) setError(e.message);
      else throw e;
    } finally {
      setBusy(false);
    }
  }

  return (
    <form ref={form} className="app" onSubmit={submit}>
      <header>
        <h1>Reset password</h1>
      </header>
      <main>
        <label>
          <span>Email</span>
          <input
            type="email"
            autoComplete="username"
            enterKeyHint="send"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
          />
        </label>
        {sentTo && (
          <p className="notice" role="status">
            If {sentTo} has an account here, a reset link is on its way. It works once, for a week. Nothing after a few
            minutes? Ask an Admin.
          </p>
        )}
        {error && (
          <p className="error" role="alert">
            {error}
          </p>
        )}
      </main>
      <div className="actions">
        <button type="button" onClick={onBack}>
          Back
        </button>
        <button className="primary" type="submit" disabled={busy}>
          Send
        </button>
      </div>
    </form>
  );
}
