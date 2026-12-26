import { useSyncExternalStore } from 'react';

export type ThemePreference = 'system' | 'light' | 'dark';

function subscribe(sync: () => void) {
  window.addEventListener('rail-theme-change', sync);
  return () => window.removeEventListener('rail-theme-change', sync);
}

function getPreference(): ThemePreference {
  const mode = document.documentElement.dataset.themePreference;
  return mode === 'system' || mode === 'dark' ? mode : 'light';
}

function setThemePreference(detail: ThemePreference) {
  window.dispatchEvent(new CustomEvent('rail-theme-request', { detail }));
}

export function useTheme() {
  const preference = useSyncExternalStore(subscribe, getPreference);
  return { preference, setThemePreference };
}
