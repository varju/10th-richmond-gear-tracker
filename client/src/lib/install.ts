import { NATIVE } from "./server";

/** Is this running from a home-screen icon (NFR-DEP-06)? The iPhone app always is. */
export function isInstalled(): boolean {
  return (
    NATIVE ||
    window.matchMedia?.("(display-mode: standalone)").matches === true ||
    (navigator as { standalone?: boolean }).standalone === true
  );
}

/** The only platform with the 7-day clearing, so the only one the install nag is for. */
export function isIos(): boolean {
  return /iPhone|iPad|iPod/.test(navigator.userAgent) || isIpadOs();
}

/** iPadOS Safari reports a Mac; a real Mac has no multi-touch. */
function isIpadOs(): boolean {
  return /Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1;
}

/** The App Store app runs on iPhone and iPad, not iPod (NFR-DEP-12). */
export function isIphoneOrIpad(): boolean {
  return /iPhone|iPad/.test(navigator.userAgent) || isIpadOs();
}

/**
 * The server's rule for the App Store link, the same pattern as events.HTTPS_LINK: https://, in any case, a host,
 * and no spaces or control characters. Not a URL parser: the server's would disagree at the edges.
 */
// oxlint-disable-next-line no-control-regex
const HTTPS_LINK = /^https:\/\/[^\x00-\x20/?#]+(?:[/?#][^\x00-\x20]*)?$/i;

export const isHttpsLink = (value: string): boolean => HTTPS_LINK.test(value);
