/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  darkMode: 'class',
  theme: {
    extend: {
      fontFamily: {
        sans: ['Inter', 'ui-sans-serif', 'system-ui', '-apple-system', 'sans-serif'],
      },
      colors: {
        canvas: {
          dark: '#0B0F17',
          light: '#F8FAFC',
        },
        card: {
          dark: '#131A26',
          light: '#FFFFFF',
        },
        accent: {
          DEFAULT: '#6366F1',
          secondary: '#3B82F6',
        },
        verdict: {
          buy: '#10B981',
          hold: '#F59E0B',
          sell: '#EF4444',
        },
      },
    },
  },
  plugins: [],
};
