import type { Metadata, Viewport } from "next";
import localFont from "next/font/local";
import { type ReactNode } from "react";

import { getDictionary, getRequestLocale } from "@/i18n/server";
import { getSiteOrigin } from "@/lib/page-metadata";
import { themeBootScript } from "@/lib/theme";

import "./globals.css";

// Bundle the fonts so production builds can run without contacting a font service.
const displayFont = localFont({
  src: [
    { path: "./fonts/BarlowCondensed-Regular.woff", weight: "400" },
    { path: "./fonts/BarlowCondensed-SemiBold.woff", weight: "600" },
    { path: "./fonts/BarlowCondensed-Bold.woff", weight: "700" },
  ],
  variable: "--font-display",
});

const sansFont = localFont({
  src: "./fonts/PublicSans.woff",
  weight: "100 900",
  variable: "--font-sans",
});

export const generateMetadata = async (): Promise<Metadata> => {
  const locale = await getRequestLocale();
  const { meta } = getDictionary(locale);
  const origin = await getSiteOrigin();

  return {
    applicationName: meta.siteName,
    description: meta.description,
    metadataBase: origin ? new URL(origin) : undefined,
    openGraph: { locale: meta.ogLocale, siteName: meta.siteName, type: "website" },
    title: { default: meta.siteName, template: `%s | ${meta.siteName}` },
  };
};

export const viewport: Viewport = {
  themeColor: [
    { color: "#eef0e8", media: "(prefers-color-scheme: light)" },
    { color: "#161512", media: "(prefers-color-scheme: dark)" },
  ],
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
};

type RootLayoutProps = {
  children: ReactNode;
};

const RootLayout = async ({ children }: RootLayoutProps) => {
  // Server-rendered from the URL's locale, so there is no English-then-flip on first paint.
  const locale = await getRequestLocale();

  return (
    <html
      className={`${displayFont.variable} ${sansFont.variable}`}
      data-scroll-behavior="smooth"
      lang={locale}
      suppressHydrationWarning
    >
      <head>
        {/* Applies a saved theme before first paint so a chosen dark page never flashes light. */}
        <script dangerouslySetInnerHTML={{ __html: themeBootScript }} />
      </head>
      <body>{children}</body>
    </html>
  );
};

export default RootLayout;
