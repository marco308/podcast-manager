import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App } from 'antd';
import { beforeEach, expect, it, vi } from 'vitest';
import { playlistsApi, podcastsApi } from '../../api';
import { playlistKeys } from '../../hooks';
import type { Playlist, PlaylistPodcast } from '../../types';
import { PlaylistFormModal } from './PlaylistFormModal';

const PLAYLIST = {
  id: 1,
  name: 'Morning',
  kind: 'standard',
  is_enabled: true,
  default_episode_limit: 0,
  default_pick_from: 'newest',
  arrangement: 'by_position',
  date_direction: 'oldest_first',
  spotify_playlist_id: null,
} as Playlist;

const member = (id: number) =>
  ({
    id,
    name: `Show ${id}`,
    publisher: null,
    image_url: null,
    is_sequential: false,
    override: { episode_limit: null, pick_from: null },
  }) as PlaylistPodcast;

// The podcasts on the server; tests change it to act as another device.
let onServer: PlaylistPodcast[];
let queryClient: QueryClient;
const onClose = vi.fn();

const form = (open: boolean, playlist: Playlist | null = PLAYLIST) => (
  <QueryClientProvider client={queryClient}>
    <App>
      <PlaylistFormModal open={open} playlist={playlist} onClose={onClose} />
    </App>
  </QueryClientProvider>
);

const removeShow = (id: number) => {
  const buttons = document.querySelectorAll(`tr[data-row-key="${id}"] button`);
  fireEvent.click(buttons[buttons.length - 1]);
};
const clickSave = () => fireEvent.click(screen.getByText('OK'));

beforeEach(() => {
  onClose.mockReset();
  onServer = [member(1), member(2)];
  // As in the app: cached data counts as fresh for a while.
  queryClient = new QueryClient({
    defaultOptions: { queries: { staleTime: 300_000, retry: false } },
  });
  vi.spyOn(podcastsApi, 'list').mockResolvedValue([]);
  vi.spyOn(playlistsApi, 'listSpotifyPlaylists').mockResolvedValue({
    items: [],
    total: 0,
    truncated: false,
  });
  vi.spyOn(playlistsApi, 'getPodcasts').mockImplementation(async () => onServer);
  vi.spyOn(playlistsApi, 'create').mockResolvedValue(PLAYLIST);
  vi.spyOn(playlistsApi, 'update').mockResolvedValue(PLAYLIST);
  vi.spyOn(playlistsApi, 'replacePodcasts').mockResolvedValue();
});

const savedItems = () =>
  vi.mocked(playlistsApi.replacePodcasts).mock.calls.map(([, body]) => ({
    items: body.items.map((i) => i.podcast_id),
    shown: body.shown_podcast_ids,
  }));

it('shows a podcast added elsewhere since the list was cached', async () => {
  queryClient.setQueryData(playlistKeys.podcasts(1), [member(1), member(2)]);
  onServer = [member(1), member(2), member(3)];
  render(form(true));

  await screen.findByText('Show 3');
  removeShow(2);
  clickSave();

  await waitFor(() => expect(savedItems()).toEqual([{ items: [1, 3], shown: [1, 2, 3] }]));
});

it('never reports a podcast as shown that arrived while the form was open', async () => {
  render(form(true));
  await screen.findByText('Show 2');
  onServer = [member(1), member(2), member(3)];
  await queryClient.invalidateQueries({ queryKey: playlistKeys.podcasts(1) });

  removeShow(2);
  clickSave();

  await waitFor(() => expect(savedItems()).toEqual([{ items: [1], shown: [1, 2] }]));
});

it('starts from the current podcasts each time it opens', async () => {
  const { rerender } = render(form(true));
  await screen.findByText('Show 2');
  rerender(form(false));
  onServer = [member(1), member(4)];
  rerender(form(true));

  await screen.findByText('Show 4');
});

it('offers a retry when the podcasts fail to load', async () => {
  vi.mocked(playlistsApi.getPodcasts).mockRejectedValueOnce(new Error('down'));
  render(form(true));

  await screen.findByText("Couldn't load this playlist's podcasts");
  fireEvent.click(screen.getByText('Retry'));

  await screen.findByText('Show 1');
});

it('stays open with the reason when the podcasts fail to save', async () => {
  vi.mocked(playlistsApi.replacePodcasts).mockRejectedValueOnce(new Error('server said no'));
  render(form(true));
  await screen.findByText('Show 2');
  removeShow(2);
  clickSave();

  await screen.findByText(/podcasts weren't: server said no/);
  expect(onClose).not.toHaveBeenCalled();

  clickSave();
  await waitFor(() => expect(onClose).toHaveBeenCalled());
  expect(savedItems()).toHaveLength(2);
});

it('creates a playlist without asking for its podcasts', async () => {
  render(form(true, null));
  fireEvent.change(await screen.findByPlaceholderText('e.g., Morning Podcasts'), {
    target: { value: 'New' },
  });
  clickSave();

  await waitFor(() => expect(onClose).toHaveBeenCalled());
  expect(playlistsApi.create).toHaveBeenCalledOnce();
  expect(playlistsApi.getPodcasts).not.toHaveBeenCalled();
  expect(playlistsApi.replacePodcasts).not.toHaveBeenCalled();
});
