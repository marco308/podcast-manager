import { lazy } from 'react';
import { BrowserRouter, Routes, Route } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ConfigProvider, App as AntApp } from 'antd';
import { AuthProvider, ThemeProvider, useTheme } from './context';
import { ErrorBoundary } from './components/common/ErrorBoundary';
import { MainLayout } from './components/Layout';
import { Login } from './pages/Login';
import { lightTheme, darkTheme } from './theme/themeConfig';
import './App.css';

// Each page is its own chunk, so the login page doesn't download the tables,
// drag and drop and time pickers. MainLayout shows the spinner meanwhile.
const Dashboard = lazy(() => import('./pages/Dashboard').then((m) => ({ default: m.Dashboard })));
const Podcasts = lazy(() => import('./pages/Podcasts').then((m) => ({ default: m.Podcasts })));
const Playlists = lazy(() => import('./pages/Playlists').then((m) => ({ default: m.Playlists })));
const PlaylistDetail = lazy(() =>
  import('./pages/PlaylistDetail').then((m) => ({ default: m.PlaylistDetail }))
);
const Settings = lazy(() => import('./pages/Settings').then((m) => ({ default: m.Settings })));

// Create React Query client
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 1000 * 60 * 5, // 5 minutes
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

function ThemedApp() {
  const { isDarkMode } = useTheme();

  return (
    <ConfigProvider theme={isDarkMode ? darkTheme : lightTheme}>
      <AntApp>
        <BrowserRouter>
          <AuthProvider>
            <Routes>
              {/* Public routes */}
              <Route path="/login" element={<Login />} />

              {/* Protected routes with layout */}
              <Route element={<MainLayout />}>
                <Route path="/" element={<Dashboard />} />
                <Route path="/podcasts" element={<Podcasts />} />
                <Route path="/playlists" element={<Playlists />} />
                <Route path="/playlists/:id" element={<PlaylistDetail />} />
                <Route path="/settings" element={<Settings />} />
              </Route>
            </Routes>
          </AuthProvider>
        </BrowserRouter>
      </AntApp>
    </ConfigProvider>
  );
}

function App() {
  return (
    <ErrorBoundary>
      <QueryClientProvider client={queryClient}>
        <ThemeProvider>
          <ThemedApp />
        </ThemeProvider>
      </QueryClientProvider>
    </ErrorBoundary>
  );
}

export default App;
