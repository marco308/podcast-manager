import { useState } from 'react';
import {
  Alert,
  Divider,
  Form,
  Input,
  InputNumber,
  Modal,
  Radio,
  Select,
  Spin,
  Switch,
  Typography,
} from 'antd';
import { ExportOutlined } from '@ant-design/icons';
import { usePlaylistPodcasts, usePodcasts, useSpotifyPlaylists } from '../../hooks';
import type {
  Arrangement,
  DateDirection,
  PickFrom,
  Playlist,
  PlaylistKind,
  Podcast,
} from '../../types';
import { getErrorMessage } from '../../api';
import { EPISODE_LIMIT_MAX } from '../../types';
import { spotifyPlaylistUrl } from '../../utils/playlistLabels';
import { LoadError } from '../common/LoadError';
import {
  modeToLimit,
  rowsFor,
  SLEEP_PRESET,
  valuesFor,
  type EpisodeLimitMode,
  type PlaylistFormValues,
} from './formValues';
import { PlaylistPodcastsEditor, type EditorRow } from './PlaylistPodcastsEditor';
import { useSavePlaylist } from './useSavePlaylist';

const { Text } = Typography;

// Membership is edited as a draft and batched with the settings on Save, so
// reordering and per-row edits don't fire a request per click. The draft
// lives in this child so a re-render of the modal never resets it.
function MembershipDraft({
  initial,
  allPodcasts,
  defaultEpisodeLimit,
  defaultPickFrom,
  orderMatters,
  kind,
  onDraft,
}: {
  initial: EditorRow[];
  allPodcasts: Podcast[];
  defaultEpisodeLimit: number;
  defaultPickFrom: PickFrom;
  orderMatters: boolean;
  kind: PlaylistKind;
  onDraft: (rows: EditorRow[]) => void;
}) {
  const [rows, setRows] = useState<EditorRow[]>(initial);
  const handleChange = (next: EditorRow[]) => {
    setRows(next);
    onDraft(next);
  };
  return (
    <PlaylistPodcastsEditor
      rows={rows}
      onChange={handleChange}
      allPodcasts={allPodcasts}
      defaultEpisodeLimit={defaultEpisodeLimit}
      defaultPickFrom={defaultPickFrom}
      orderMatters={orderMatters}
      kind={kind}
    />
  );
}

export interface PlaylistFormModalProps {
  open: boolean;
  // null creates a new playlist; otherwise edits this one.
  playlist: Playlist | null;
  onClose: () => void;
  onSaved?: (playlist: Playlist) => void;
}

// Every open gets a fresh mount, and with it a fresh form store. Unmounting
// the <Form> (`destroyOnHidden`) is not enough: the store belongs to
// `useForm`, which outlives it, and on remount the store's old values win
// over the new `initialValues` — so editing one playlist after another
// showed the previous one's name and settings, and saving would have
// written them to the wrong playlist. The key only changes on open, so the
// close animation still plays.
export function PlaylistFormModal(props: PlaylistFormModalProps) {
  const [session, setSession] = useState(0);
  const [wasOpen, setWasOpen] = useState(props.open);
  if (props.open !== wasOpen) {
    setWasOpen(props.open);
    if (props.open) setSession((s) => s + 1);
  }
  return <PlaylistFormModalContent key={session} {...props} />;
}

function PlaylistFormModalContent({ open, playlist, onClose, onSaved }: PlaylistFormModalProps) {
  const { save, saving } = useSavePlaylist(playlist);
  const { data: allPodcasts } = usePodcasts();
  const spotifyPlaylists = useSpotifyPlaylists(open);
  // Current members, only needed when editing, and always re-read on open:
  // the cache can't know about a podcast added from another device.
  // A failed load gets an error with a retry instead of an endless spinner.
  const {
    data: members,
    error: membersError,
    refetch: refetchMembers,
    isFetching: membersFetching,
  } = usePlaylistPodcasts(playlist?.id ?? 0, { alwaysRefetch: true });
  // The members as they were when the form opened, taken once. The editor
  // starts from this list and Save compares the draft with the same list: a
  // podcast that arrives in a later refetch was never on screen, so it must
  // not look like one the user removed (issue #431). The body is not
  // rendered until the snapshot exists.
  const [snapshot, setSnapshot] = useState<EditorRow[] | null>(null);
  if (playlist && !snapshot && members && !membersFetching) {
    setSnapshot(rowsFor(members));
  }
  const membersReady = !playlist || snapshot !== null;
  const initialRows = snapshot ?? [];
  const [draft, setDraft] = useState<EditorRow[] | null>(null);
  const [form] = Form.useForm<PlaylistFormValues>();

  const kind = Form.useWatch('kind', form) ?? playlist?.kind ?? 'standard';
  const sleep = kind === 'sleep';
  const arrangement = Form.useWatch('arrangement', form);
  const episodeLimitMode = Form.useWatch('episode_limit_mode', form);
  const customLimit = Form.useWatch('custom_episode_limit', form);
  const watchedPick = Form.useWatch('default_pick_from', form);
  const linkedSpotifyId = Form.useWatch('spotify_playlist_id', form);

  const spotifyUrl = spotifyPlaylistUrl(playlist?.spotify_playlist_id);

  // Choosing Sleep presets the sleep defaults; going back to Standard drops a
  // `random` pick, which a standard playlist refuses (the server does the
  // same to a playlist switched by PATCH).
  const handleValuesChange = (changed: Partial<PlaylistFormValues>) => {
    if (changed.kind === 'sleep') {
      form.setFieldsValue(SLEEP_PRESET);
    } else if (
      changed.kind === 'standard' &&
      form.getFieldValue('default_pick_from') === 'random'
    ) {
      form.setFieldsValue({ default_pick_from: 'newest' });
    }
  };

  const handleClose = () => {
    setDraft(null);
    onClose();
  };

  const handleSubmit = async () => {
    let values: PlaylistFormValues;
    try {
      values = await form.validateFields();
    } catch {
      // Form validation error — Ant Design shows inline errors automatically
      return;
    }

    const saved = await save({
      values,
      shownRows: initialRows,
      draftRows: draft ?? initialRows,
    });
    if (!saved) return;
    onSaved?.(saved);
    handleClose();
  };

  return (
    <Modal
      title={playlist ? 'Edit Playlist' : 'Add Playlist'}
      open={open}
      onOk={handleSubmit}
      onCancel={handleClose}
      confirmLoading={saving}
      okButtonProps={{ disabled: !membersReady }}
      width={880}
      // Fresh values on each open come from the remount in
      // PlaylistFormModal; this just frees the closed form.
      destroyOnHidden
    >
      {!membersReady && membersError ? (
        <LoadError
          style={{ marginTop: 16 }}
          title="Couldn't load this playlist's podcasts"
          error={membersError}
          onRetry={() => void refetchMembers()}
          retrying={membersFetching}
        />
      ) : !membersReady ? (
        <div style={{ textAlign: 'center', padding: 32 }}>
          <Spin />
        </div>
      ) : (
        <Form<PlaylistFormValues>
          form={form}
          layout="vertical"
          style={{ marginTop: 16 }}
          initialValues={valuesFor(playlist)}
          onValuesChange={handleValuesChange}
        >
          <Form.Item
            name="name"
            label="Name"
            extra={
              playlist?.spotify_playlist_id
                ? 'Renaming here also renames the playlist on Spotify'
                : undefined
            }
            rules={[{ required: true, message: 'Please enter a name' }]}
          >
            <Input placeholder="e.g., Morning Podcasts" />
          </Form.Item>
          <Form.Item
            name="kind"
            label="Kind"
            extra={
              sleep
                ? "Sleep plays only episodes you've already finished — for falling asleep to."
                : "Standard plays episodes you haven't finished yet."
            }
          >
            <Radio.Group
              optionType="button"
              buttonStyle="solid"
              options={[
                { value: 'standard', label: 'Standard' },
                { value: 'sleep', label: 'Sleep' },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="spotify_playlist_id"
            label="Spotify playlist"
            extra={
              <>
                {spotifyUrl ? (
                  <span>
                    Currently linked to{' '}
                    <a href={spotifyUrl} target="_blank" rel="noopener noreferrer">
                      this Spotify playlist <ExportOutlined />
                    </a>
                    . Clearing this leaves that playlist alone on Spotify and creates a new one on
                    the next run.
                  </span>
                ) : (
                  'Leave empty and a new Spotify playlist is created on the first run, or pick one of your own playlists to take it over'
                )}
                {spotifyPlaylists.data?.truncated && (
                  // The server stops at 20 pages of 50 (issue #311).
                  <div>
                    Only the first 1,000 playlists in your Spotify library were checked, so some of
                    yours may be missing from this list.
                  </div>
                )}
              </>
            }
          >
            <Select<string>
              allowClear
              showSearch
              optionFilterProp="label"
              placeholder="Create a new Spotify playlist on the first run"
              loading={spotifyPlaylists.isLoading}
              notFoundContent={
                spotifyPlaylists.isError
                  ? `Couldn't load your Spotify playlists: ${getErrorMessage(spotifyPlaylists.error)}`
                  : undefined
              }
              // Only playlists the user owns are listed; one already linked to
              // another managed playlist is shown but can't be picked.
              options={(spotifyPlaylists.data?.items ?? []).map((sp) => {
                const linkedElsewhere =
                  sp.linked_playlist_id !== null && sp.linked_playlist_id !== playlist?.id;
                return {
                  value: sp.id,
                  label: sp.name || sp.id,
                  disabled: linkedElsewhere,
                  title: linkedElsewhere ? 'Already linked to another playlist' : undefined,
                };
              })}
              optionRender={(option) => {
                const sp = spotifyPlaylists.data?.items.find((p) => p.id === option.value);
                if (!sp) return option.label;
                const linkedElsewhere =
                  sp.linked_playlist_id !== null && sp.linked_playlist_id !== playlist?.id;
                return (
                  <span>
                    {sp.name || sp.id}{' '}
                    <Text type="secondary">
                      {linkedElsewhere
                        ? '· already linked to another playlist'
                        : `· ${sp.item_count} item${sp.item_count === 1 ? '' : 's'}`}
                    </Text>
                  </span>
                );
              }}
            />
          </Form.Item>
          {linkedSpotifyId && (
            <Alert
              type="warning"
              showIcon
              style={{ marginTop: -8, marginBottom: 24 }}
              message="This Spotify playlist will be fully overwritten on every rebuild. Anything you add to it in Spotify will be removed."
            />
          )}

          <Form.Item
            name="arrangement"
            label="Arrangement"
            extra="Group each podcast's episodes in the order you drag them, merge every episode by release date, or shuffle podcasts together (each podcast's own episodes stay in order)"
            rules={[{ required: true, message: 'Please choose an arrangement' }]}
          >
            <Select<Arrangement>
              options={[
                { value: 'by_position', label: 'In podcast order' },
                { value: 'by_date', label: 'By release date' },
                { value: 'shuffle', label: 'Shuffled' },
              ]}
            />
          </Form.Item>
          {arrangement === 'by_date' && (
            <Form.Item
              name="date_direction"
              label="Direction"
              extra="Which end of the merged timeline the playlist starts from"
              rules={[{ required: true, message: 'Please choose a direction' }]}
            >
              <Select<DateDirection>
                options={[
                  { value: 'newest_first', label: 'Newest first' },
                  { value: 'oldest_first', label: 'Oldest first' },
                ]}
              />
            </Form.Item>
          )}

          <Form.Item
            name="episode_limit_mode"
            label="Episodes per podcast"
            extra="Default for every podcast in this playlist; individual podcasts can override it below"
            rules={[{ required: true, message: 'Please choose how many episodes to include' }]}
          >
            <Select<EpisodeLimitMode>
              options={[
                { value: 'all', label: sleep ? 'All played' : 'All unplayed' },
                { value: 'latest', label: sleep ? 'Just 1' : 'Latest only' },
                { value: 'custom', label: 'Up to…' },
              ]}
            />
          </Form.Item>
          {episodeLimitMode === 'custom' && (
            <Form.Item
              name="custom_episode_limit"
              label="Maximum episodes"
              extra={`Between 2 and ${EPISODE_LIMIT_MAX} ${sleep ? 'played' : 'unplayed'} episodes per podcast`}
              rules={[{ required: true, message: 'Please enter a maximum' }]}
            >
              <InputNumber min={2} max={EPISODE_LIMIT_MAX} precision={0} style={{ width: 160 }} />
            </Form.Item>
          )}

          <Form.Item
            name="default_pick_from"
            label="Take from"
            extra={
              sleep
                ? 'Random takes a fresh sample of played episodes on every rebuild. Sequential hints are ignored on sleep playlists.'
                : 'Sequential podcasts always take from the oldest unfinished episode unless overridden below'
            }
            rules={[{ required: true, message: 'Please choose where to take episodes from' }]}
          >
            <Select<PickFrom>
              options={[
                { value: 'newest', label: 'Newest' },
                { value: 'oldest', label: 'Oldest' },
                ...(sleep ? [{ value: 'random' as const, label: 'Random' }] : []),
              ]}
            />
          </Form.Item>

          <Form.Item
            name="is_enabled"
            label="Enabled"
            valuePropName="checked"
            extra="Disabled playlists are never written to on Spotify: no daily rebuild, no cleanup of played episodes, and Run is unavailable. The Spotify playlist keeps whatever it had."
          >
            <Switch />
          </Form.Item>

          <Divider style={{ margin: '8px 0 16px' }}>
            <Text strong>Podcasts</Text>
          </Divider>
          <MembershipDraft
            initial={initialRows}
            allPodcasts={allPodcasts ?? []}
            defaultEpisodeLimit={modeToLimit(episodeLimitMode ?? 'all', customLimit)}
            defaultPickFrom={watchedPick ?? 'newest'}
            orderMatters={(arrangement ?? 'by_position') === 'by_position'}
            kind={kind}
            onDraft={setDraft}
          />
        </Form>
      )}
    </Modal>
  );
}
