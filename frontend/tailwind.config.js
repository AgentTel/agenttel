/** @type {import('tailwindcss').Config} */

// The old primary-* scale reads RGB channels from tokens.css, so opacity modifiers
// (bg-primary-500/10) still work. Text gets its own ramp: dark mode needs light text
// on dark surfaces but dark fills under white text (see tokens.css).
const STEPS = [50, 100, 200, 300, 400, 500, 600, 700, 800, 900]
const ramp = kind => Object.fromEntries(STEPS.map(n => [n, `rgb(var(--p-${kind}-${n}) / <alpha-value>)`]))

export default {
  content: [
    './index.html',
    './src/**/*.{js,ts,jsx,tsx}',
  ],
  darkMode: 'class',
  theme: {
    extend: {
      colors: {
        primary: ramp('fill'),
        // Design tokens (tokens.css): the names new code uses
        bg: 'var(--bg)',
        line: { DEFAULT: 'var(--line)', strong: 'var(--line-strong)' },
        text: { DEFAULT: 'var(--text)', 2: 'var(--text-2)', 3: 'var(--text-3)' },
        faint: 'var(--faint)',
        accent: {
          DEFAULT: 'var(--accent)',
          hover: 'var(--accent-hover)',
          soft: 'var(--accent-soft)',
          'soft-hover': 'var(--accent-soft-hover)',
          text: 'var(--accent-text)',
          solid: 'var(--accent-solid)',
        },
        'on-accent': 'var(--on-accent)',
        ok: { DEFAULT: 'var(--ok)', soft: 'var(--ok-soft)', text: 'var(--ok-text)' },
        warn: { DEFAULT: 'var(--warn)', soft: 'var(--warn-soft)', text: 'var(--warn-text)' },
        bad: { DEFAULT: 'var(--bad)', soft: 'var(--bad-soft)', text: 'var(--bad-text)' },
        wu: { DEFAULT: 'var(--wu)', soft: 'var(--wu-soft)', text: 'var(--wu-text)' },
        fe: { DEFAULT: 'var(--fe)', soft: 'var(--fe-soft)', text: 'var(--fe-text)' },
        nodata: 'var(--nodata)',
        hatch: 'var(--hatch)',
        scrim: 'var(--scrim)',
        surface: {
          DEFAULT: 'var(--surface)',
          2: 'var(--surface-2)',
          50: 'var(--color-surface-50, #f8f9fa)',
          100: 'var(--color-surface-100, #f1f3f4)',
          200: 'var(--color-surface-200, #e8eaed)',
          300: 'var(--color-surface-300, #dadce0)',
          400: 'var(--color-surface-400, #bdc1c6)',
          500: 'var(--color-surface-500, #9aa0a6)',
          600: 'var(--color-surface-600, #80868b)',
          700: 'var(--color-surface-700, #5f6368)',
          800: 'var(--color-surface-800, #3c4043)',
          900: 'var(--color-surface-900, #202124)',
        },
        // CSS variable-based theme colors (switch between light/dark via .dark class)
        'theme-bg': {
          primary: 'var(--color-bg-primary)',
          secondary: 'var(--color-bg-secondary)',
          tertiary: 'var(--color-bg-tertiary)',
          inset: 'var(--color-bg-inset)',
        },
        'theme-text': {
          primary: 'var(--color-text-primary)',
          secondary: 'var(--color-text-secondary)',
          tertiary: 'var(--color-text-tertiary)',
        },
        'theme-border': {
          primary: 'var(--color-border-primary)',
          secondary: 'var(--color-border-secondary)',
        },
        'theme-card': {
          bg: 'var(--color-card-bg)',
          border: 'var(--color-card-border)',
          hover: 'var(--color-card-hover)',
        },
        'theme-sidebar': {
          bg: 'var(--color-sidebar-bg)',
          border: 'var(--color-sidebar-border)',
        },
        'theme-code': {
          bg: 'var(--color-code-bg)',
          text: 'var(--color-code-text)',
        },
      },
      textColor: {
        primary: ramp('text'),
      },
      fontFamily: {
        sans: ['var(--font)'],
        mono: ['var(--mono)'],
      },
      spacing: {
        row: 'var(--row-h)',
        control: 'var(--control-h)',
      },
      borderRadius: {
        token: 'var(--r)',
        'token-sm': 'var(--r-sm)',
      },
      fontSize: {
        'micro': '9px',
        'tiny': ['10px', { lineHeight: '14px' }],
        'caption': ['11px', { lineHeight: '16px' }],
      },
      keyframes: {
        'fade-in': {
          '0%': { opacity: '0', transform: 'translateY(4px)' },
          '100%': { opacity: '1', transform: 'translateY(0)' },
        },
        'slide-in-right': {
          '0%': { opacity: '0', transform: 'translateX(100%)' },
          '100%': { opacity: '1', transform: 'translateX(0)' },
        },
        'slide-out-right': {
          '0%': { opacity: '1', transform: 'translateX(0)' },
          '100%': { opacity: '0', transform: 'translateX(100%)' },
        },
        'pulse-dot': {
          '0%, 100%': { opacity: '1' },
          '50%': { opacity: '0.4' },
        },
        'scale-in': {
          '0%': { transform: 'scale(0.95)', opacity: '0' },
          '100%': { transform: 'scale(1)', opacity: '1' },
        },
        'fade-in-up': {
          from: { opacity: '0', transform: 'translateY(24px)' },
          to: { opacity: '1', transform: 'translateY(0)' },
        },
        'fade-out': {
          from: { opacity: '1' },
          to: { opacity: '0' },
        },
        'skeleton': {
          '0%': { backgroundPosition: '-200% 0' },
          '100%': { backgroundPosition: '200% 0' },
        },
        'pulse-green': {
          '0%': { boxShadow: '0 0 0 0 rgba(34, 197, 94, 0.4)' },
          '50%': { boxShadow: '0 0 0 4px rgba(34, 197, 94, 0.2)' },
          '100%': { boxShadow: '0 0 0 0 rgba(34, 197, 94, 0)' },
        },
        'card-resolve-out': {
          from: { opacity: '1', maxHeight: '600px' },
          to: { opacity: '0', maxHeight: '0', padding: '0', marginTop: '0', marginBottom: '0', overflow: 'hidden' },
        },
      },
      animation: {
        'fade-in': 'fade-in 0.2s ease-out',
        'fade-out': 'fade-out 0.15s ease-in',
        'slide-in-right': 'slide-in-right 0.2s ease-out',
        'slide-out-right': 'slide-out-right 0.15s ease-in',
        'pulse-dot': 'pulse-dot 2s ease-in-out infinite',
        'scale-in': 'scale-in 0.2s ease-out',
        'fade-in-up': 'fade-in-up 0.7s ease-out forwards',
        'skeleton': 'skeleton 1.5s ease-in-out infinite',
        'pulse-green': 'pulse-green 0.5s ease-in-out 2',
        'card-resolve-out': 'card-resolve-out 0.3s ease-in forwards',
      },
      boxShadow: {
        'pop': 'var(--shadow-pop)',
        'card': 'var(--shadow-card)',
        'card-hover': 'var(--shadow-card-hover)',
        'elevated': 'var(--shadow-elevated)',
      },
    },
  },
  plugins: [],
}
