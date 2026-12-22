import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen } from '@testing-library/react';
import { App } from 'antd';
import { expect, it, vi } from 'vitest';
import { authApi, playlistsApi, podcastsApi } from '../api';
import { AuthProvider } from '../context';
import { Dashboard } from './Dashboard';

it('says the lists failed to load instead of showing counts of 0', async () => {
  vi.spyOn(authApi, 'checkStatus').mockResolvedValue(false);
  vi.spyOn(playlistsApi, 'list').mockResolvedValue([]);
  vi.spyOn(podcastsApi, 'list').mockRejectedValueOnce(new Error('down')).mockResolvedValue([]);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <App>
        <AuthProvider>
          <Dashboard />
        </AuthProvider>
      </App>
    </QueryClientProvider>
  );

  await screen.findByText('Failed to load the dashboard');
  expect(screen.queryByText('Total Podcasts')).toBeNull();

  fireEvent.click(screen.getByText('Retry'));
  await screen.findByText('Total Podcasts');
});
