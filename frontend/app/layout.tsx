import type { Metadata } from 'next'
import localFont from 'next/font/local'
import '../styles/globals.css'
import { ThemeProvider } from '@/lib/theme'
// Phase 2 §3.6 — AuthProvider lives in (app)/layout.tsx, NOT root.
// Marketing routes ((marketing)/) skip the auth hydration cycle entirely.

// ─── Type system: two superfamilies, three roles ─────────────────────────────
// Barlow Condensed  → instrument lettering: legends, headings, large numerals (--font-label)
// Barlow            → text: UI copy, brief lines, H3RO's answers               (--font-ui)
// IBM Plex Mono     → data: dates, counts, ids, source tags, receipts          (--font-data)
// Barlow's lineage is road signage and gauge lettering; Plex Mono's is the typewriter. Both are
// open-licensed (SIL OFL). Six families used to load here (Archivo, Archivo Black and Plex Serif
// are gone): the mix, not any one face, was what made the UI read as unrelated parts.
// The semantic names (--font-label/--font-ui/--font-data) are defined in styles/globals.css.
// Self-hosted (app/fonts, licences in LICENSES.md), not next/font/google: that loader fetches from
// fonts.googleapis.com at build time, and when that response is malformed the whole build fails
// (it failed CI on PR #9, 2026-11-28, with an error that had nothing to do with the code).
const barlowCondensed = localFont({
  src: [
    { path: './fonts/BarlowCondensed-500.woff2', weight: '500', style: 'normal' },
    { path: './fonts/BarlowCondensed-600.woff2', weight: '600', style: 'normal' },
    { path: './fonts/BarlowCondensed-700.woff2', weight: '700', style: 'normal' },
  ],
  variable: '--font-barlow-condensed',
  display: 'swap',
})

const barlow = localFont({
  src: [
    { path: './fonts/Barlow-400.woff2', weight: '400', style: 'normal' },
    { path: './fonts/Barlow-500.woff2', weight: '500', style: 'normal' },
    { path: './fonts/Barlow-600.woff2', weight: '600', style: 'normal' },
  ],
  variable: '--font-barlow',
  display: 'swap',
})

const ibmPlexMono = localFont({
  src: [
    { path: './fonts/IBMPlexMono-400.woff2', weight: '400', style: 'normal' },
    { path: './fonts/IBMPlexMono-500.woff2', weight: '500', style: 'normal' },
  ],
  variable: '--font-ibm-plex-mono',
  display: 'swap',
})

export const metadata: Metadata = {
  title: 'The FOUND3RY — by h3ros',
  description: 'Workspace graph for multi-venture operators. Built by h3ros.',
}

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html
      lang="en"
      className={`${barlowCondensed.variable} ${barlow.variable} ${ibmPlexMono.variable}`}
      suppressHydrationWarning
    >
      <body>
        <ThemeProvider>{children}</ThemeProvider>
      </body>
    </html>
  )
}
