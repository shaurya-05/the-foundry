import type { Metadata } from 'next'
import { Barlow_Condensed, Barlow, IBM_Plex_Mono } from 'next/font/google'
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
const barlowCondensed = Barlow_Condensed({
  subsets: ['latin'],
  weight: ['500', '600', '700'],
  variable: '--font-barlow-condensed',
  display: 'swap',
})

const barlow = Barlow({
  subsets: ['latin'],
  weight: ['400', '500', '600'],
  variable: '--font-barlow',
  display: 'swap',
})

const ibmPlexMono = IBM_Plex_Mono({
  subsets: ['latin'],
  weight: ['400', '500'],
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
