import { useState } from 'react';
import {
  App,
  Typography,
  Button,
  Table,
  Space,
  Tag,
  Popconfirm,
  Grid,
  Tooltip,
  Checkbox,
} from 'antd';
import {
  PlusOutlined,
  ThunderboltOutlined,
  DeleteOutlined,
  EditOutlined,
  ExportOutlined,
} from '@ant-design/icons';
import type { TableProps } from 'antd';
import { Link } from 'react-router';
import dayjs from 'dayjs';
import {
  usePlaylists,
  useDeletePlaylist,
  useRunPlaylistWithFeedback,
  useRunAllPlaylistsWithFeedback,
} from '../hooks';
import {
  LastRunTag,
  LoadError,
  LoadingSpinner,
  PlaylistFormModal,
  RunPlaylistButton,
  SleepTag,
} from '../components';
import { getErrorMessage } from '../api';
import { arrangementLabel, ruleSummary, spotifyPlaylistUrl } from '../utils/playlistLabels';
import type { Playlist } from '../types';

const { Title, Text } = Typography;
const { useBreakpoint } = Grid;

export function Playlists() {
  const { message } = App.useApp();
  const { data: playlists, isLoading, isFetching, error, refetch } = usePlaylists();
  const deletePlaylist = useDeletePlaylist();
  const { run: handleRun, isRunning } = useRunPlaylistWithFeedback();
  const { runAll: handleRunAll, isPending: runAllPending } = useRunAllPlaylistsWithFeedback();
  const screens = useBreakpoint();
  const isMobile = !screens.md;

  const [isModalOpen, setIsModalOpen] = useState(false);
  const [editingPlaylist, setEditingPlaylist] = useState<Playlist | null>(null);
  // "Also delete on Spotify" checkbox in the delete confirm; reset each time
  // a confirm opens so it never carries over to another playlist.
  const [removeFromSpotify, setRemoveFromSpotify] = useState(false);

  const openCreateModal = () => {
    setEditingPlaylist(null);
    setIsModalOpen(true);
  };

  const openEditModal = (playlist: Playlist) => {
    setEditingPlaylist(playlist);
    setIsModalOpen(true);
  };

  const handleDelete = async (playlist: Playlist) => {
    const alsoSpotify = removeFromSpotify && !!playlist.spotify_playlist_id;
    try {
      await deletePlaylist.mutateAsync({ id: playlist.id, removeFromSpotify: alsoSpotify });
      message.success(
        alsoSpotify ? 'Playlist deleted from the app and Spotify' : 'Playlist deleted'
      );
    } catch (err: unknown) {
      message.error(getErrorMessage(err));
    }
  };

  const columns: TableProps<Playlist>['columns'] = [
    {
      title: 'Name',
      dataIndex: 'name',
      key: 'name',
      render: (name: string, record: Playlist) => (
        <div>
          <Link to={`/playlists/${record.id}`}>
            <Text strong>{name}</Text>
          </Link>
          {record.kind === 'sleep' && <SleepTag style={{ marginLeft: 8 }} />}
          <LastRunTag playlist={record} style={{ marginLeft: 8 }} />
          {isMobile && (
            <div style={{ marginTop: 4 }}>
              <Tag color="blue">
                {ruleSummary(record.default_episode_limit, record.default_pick_from, record.kind)}
              </Tag>
              {record.is_enabled ? <Tag color="success">On</Tag> : <Tag color="default">Off</Tag>}
              {spotifyPlaylistUrl(record.spotify_playlist_id) && (
                <a
                  href={spotifyPlaylistUrl(record.spotify_playlist_id) ?? undefined}
                  target="_blank"
                  rel="noopener noreferrer"
                  style={{ fontSize: 12 }}
                >
                  Spotify <ExportOutlined />
                </a>
              )}
            </div>
          )}
        </div>
      ),
    },
    {
      title: 'Rule',
      key: 'rule',
      responsive: ['md'] as const,
      render: (_, record) => (
        <Tooltip title="Default episodes per podcast · where they are taken from">
          <Tag color={record.default_episode_limit === 0 ? 'blue' : 'green'}>
            {ruleSummary(record.default_episode_limit, record.default_pick_from, record.kind)}
          </Tag>
        </Tooltip>
      ),
    },
    {
      title: 'Arrangement',
      key: 'arrangement',
      responsive: ['lg'] as const,
      render: (_, record) => <Text>{arrangementLabel(record)}</Text>,
    },
    {
      title: 'Podcasts',
      dataIndex: 'podcast_count',
      key: 'podcast_count',
      responsive: ['md'] as const,
      align: 'center',
      width: 100,
      render: (count: number) => <Text>{count}</Text>,
    },
    {
      title: 'Spotify Playlist',
      dataIndex: 'spotify_playlist_id',
      key: 'spotify_playlist_id',
      responsive: ['lg'] as const,
      render: (id: string | null) => {
        const url = spotifyPlaylistUrl(id);
        return url ? (
          <a href={url} target="_blank" rel="noopener noreferrer">
            Open in Spotify <ExportOutlined />
          </a>
        ) : (
          <Tooltip title="Created on the first run">
            <Text type="secondary">Not created yet</Text>
          </Tooltip>
        );
      },
    },
    {
      title: 'Enabled',
      dataIndex: 'is_enabled',
      key: 'is_enabled',
      responsive: ['md'] as const,
      render: (enabled: boolean) =>
        enabled ? <Tag color="success">Enabled</Tag> : <Tag color="default">Disabled</Tag>,
    },
    {
      title: 'Last Updated',
      dataIndex: 'last_updated_at',
      key: 'last_updated_at',
      responsive: ['xl'] as const,
      render: (date: string | null) => (
        <Text type="secondary">{date ? dayjs(date).fromNow() : 'Never'}</Text>
      ),
    },
    {
      title: 'Actions',
      key: 'actions',
      width: isMobile ? 100 : undefined,
      render: (_, record) => (
        <Space size={isMobile ? 4 : 8}>
          <RunPlaylistButton
            playlist={record}
            onRun={(playlistId) => void handleRun(playlistId)}
            running={isRunning(record.id)}
            size="small"
            iconOnly={isMobile}
          />
          <Tooltip title="Edit">
            <Button
              size="small"
              icon={<EditOutlined />}
              onClick={() => openEditModal(record)}
              aria-label="Edit playlist"
            />
          </Tooltip>
          <Popconfirm
            title="Delete playlist"
            description={
              <Space direction="vertical" size={8} style={{ maxWidth: 280 }}>
                <Text>
                  {record.spotify_playlist_id
                    ? 'Stop managing this playlist? The Spotify playlist is kept (and no longer updated) unless you remove it too.'
                    : 'Delete this playlist? It has not been created on Spotify yet.'}
                </Text>
                {record.spotify_playlist_id && (
                  <Checkbox
                    checked={removeFromSpotify}
                    onChange={(e) => setRemoveFromSpotify(e.target.checked)}
                  >
                    Also delete it on Spotify
                  </Checkbox>
                )}
              </Space>
            }
            onOpenChange={(open) => {
              if (open) setRemoveFromSpotify(false);
            }}
            onConfirm={() => handleDelete(record)}
            okText="Delete"
            okButtonProps={{ danger: true }}
          >
            <Tooltip title="Delete">
              <Button size="small" icon={<DeleteOutlined />} danger aria-label="Delete playlist" />
            </Tooltip>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  if (isLoading) {
    return <LoadingSpinner tip="Loading playlists..." />;
  }

  // A failed refresh keeps showing the list that did load.
  if (error && !playlists) {
    return (
      <LoadError
        title="Failed to load playlists"
        error={error}
        onRetry={() => void refetch()}
        retrying={isFetching}
      />
    );
  }

  return (
    <div>
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          marginBottom: 24,
          flexWrap: 'wrap',
          gap: 12,
        }}
      >
        <div style={{ minWidth: 0 }}>
          <Title level={4} style={{ marginBottom: 4 }}>
            Playlists
          </Title>
          <Text type="secondary">Manage your automated playlist mappings</Text>
        </div>
        <div>
          <Space wrap>
            <Button icon={<ThunderboltOutlined />} onClick={handleRunAll} loading={runAllPending}>
              Update All
            </Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={openCreateModal}>
              Add Playlist
            </Button>
          </Space>
        </div>
      </div>

      <div style={{ overflowX: 'auto' }}>
        <Table dataSource={playlists} columns={columns} rowKey="id" pagination={false} />
      </div>

      <PlaylistFormModal
        open={isModalOpen}
        playlist={editingPlaylist}
        onClose={() => setIsModalOpen(false)}
      />
    </div>
  );
}
