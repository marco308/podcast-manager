import { useState } from 'react';
import { App } from 'antd';
import { isAxiosError } from 'axios';
import { getErrorMessage } from '../../api';
import { useCreatePlaylist, useReplacePlaylistPodcasts, useUpdatePlaylist } from '../../hooks';
import type { Playlist } from '../../types';
import { settingsFrom, type PlaylistFormValues } from './formValues';
import { membershipToSave, type MembershipRow } from './membership';

// Save failures whose server message is worth showing verbatim.
const EXPLAINED_SAVE_ERRORS = [400, 409, 502];

interface SaveInput {
  values: PlaylistFormValues;
  // The podcasts the form opened with, and as they are now.
  shownRows: MembershipRow[];
  draftRows: MembershipRow[];
}

// Saves the playlist form: the settings, then the podcasts. Reports the
// outcome itself, and resolves to the playlist, or to null if the form should
// stay open for another try.
export function useSavePlaylist(playlist: Playlist | null) {
  const { message } = App.useApp();
  const createPlaylist = useCreatePlaylist();
  const updatePlaylist = useUpdatePlaylist();
  const replacePodcasts = useReplacePlaylistPodcasts();
  // A playlist this form has already created. If its podcasts then failed to
  // save, trying again must update it rather than create a second one.
  const [created, setCreated] = useState<Playlist | null>(null);
  const existing = playlist ?? created;

  const save = async ({ values, shownRows, draftRows }: SaveInput): Promise<Playlist | null> => {
    const settings = settingsFrom(values);
    let saved: Playlist;
    try {
      if (existing) {
        saved = await updatePlaylist.mutateAsync({ id: existing.id, data: settings });
      } else {
        saved = await createPlaylist.mutateAsync(settings);
        setCreated(saved);
      }
    } catch (err: unknown) {
      // The server says what it refused: a rename Spotify rejected (502,
      // nothing saved), or a Spotify link that isn't yours (400) or is
      // already linked elsewhere (409, issue #245). Surface those; anything
      // else stays generic.
      const status = isAxiosError(err) ? err.response?.status : undefined;
      message.error(
        status !== undefined && EXPLAINED_SAVE_ERRORS.includes(status)
          ? getErrorMessage(err)
          : 'Failed to save playlist'
      );
      return null;
    }

    // Saved after the settings, so a new playlist has an id and a `random`
    // override is only sent once the playlist is a sleep one. The podcasts are
    // all-or-nothing, so a failure leaves them exactly as they were.
    const podcasts = membershipToSave(shownRows, draftRows, values.kind);
    if (podcasts) {
      try {
        await replacePodcasts.mutateAsync({ playlistId: saved.id, data: podcasts });
      } catch (err: unknown) {
        message.error(
          `The playlist's settings were saved, but its podcasts weren't: ${getErrorMessage(err)}`
        );
        return null;
      }
    }

    message.success(playlist ? 'Playlist updated' : 'Playlist created');
    return saved;
  };

  return {
    save,
    saving: createPlaylist.isPending || updatePlaylist.isPending || replacePodcasts.isPending,
  };
}
