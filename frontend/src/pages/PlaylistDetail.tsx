import { useState } from 'react';
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Grid,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd';
import type { TableProps } from 'antd';
import { ArrowLeftOutlined, EditOutlined, ExportOutlined } from '@ant-design/icons';
import { Link, useParams } from 'react-router';
import dayjs from 'dayjs';
import { usePlaylist, usePlaylistPodcasts, useRunPlaylistWithFeedback } from '../hooks';
import {
  LastRunTag,
  LoadingSpinner,
  PlaylistFormModal,
  PodcastCell,
  RunPlaylistButton,
  SleepTag,
} from '../components';
import { getErrorMessage } from '../api';
import {
  arrangementLabel,
  dateDirectionLabel,
  episodeLimitLabel,
  pickFromLabel,
  ruleSourceLabel,
  ruleSummary,
  spotifyPlaylistUrl,
} from '../utils/playlistLabels';
import type { Playlist, PlaylistPodcast } from '../types';

const { Title, Text } = Typography;
const { useBreakpoint } = Grid;

function hasOverride(podcast: PlaylistPodcast): boolean {
  return podcast.override.episode_limit !== null || podcast.override.pick_from !== null;
}

// Read-only view of the playlist's podcasts with the rule each one resolves
// to. Editing (membership, order, per-row overrides) lives in the shared
// PlaylistFormModal so there is exactly one place that changes a playlist.
function PodcastsSection({ playlist, onEdit }: { playlist: Playlist; onEdit: () => void }) {
  const { data: podcasts, isLoading, error } = usePlaylistPodcasts(playlist.id);
  const orderMatters = playlist.arrangement === 'by_position';

  const columns: TableProps<PlaylistPodcast>['columns'] = [
    {
      title: '#',
      key: 'position',
      width: 48,
      align: 'center',
      render: (_, __, index) => (
        <Text type={orderMatters ? undefined : 'secondary'}>{index + 1}</Text>
      ),
    },
    {
      title: 'Podcast',
      key: 'podcast',
      render: (_, row) => <PodcastCell podcast={row} nameWidth={260} />,
    },
    {
      title: 'Rule',
      key: 'rule',
      width: 260,
      render: (_, row) => (
        <Space size={6} wrap>
          <Tag color={hasOverride(row) ? 'purple' : 'default'} style={{ margin: 0 }}>
            {ruleSummary(row.rule.episode_limit, row.rule.pick_from, playlist.kind)}
          </Tag>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {ruleSourceLabel(row.rule)}
          </Text>
        </Space>
      ),
    },
  ];

  return (
    <Card
      title={`Podcasts (${podcasts?.length ?? playlist.podcast_count})`}
      extra={
        <Button size="small" icon={<EditOutlined />} onClick={onEdit}>
          Edit podcasts
        </Button>
      }
    >
      {error ? (
        <Alert
          type="error"
          message="Failed to load podcasts"
          description={getErrorMessage(error)}
          showIcon
        />
      ) : (
        <>
          {!orderMatters && (
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 12 }}
              message={
                playlist.arrangement === 'shuffle'
                  ? 'This playlist is shuffled, so the order below is not used.'
                  : 'This playlist is arranged by release date, so the order below is not used.'
              }
            />
          )}
          <Table<PlaylistPodcast>
            size="small"
            rowKey="id"
            loading={isLoading}
            pagination={false}
            dataSource={podcasts ?? []}
            columns={columns}
            locale={{ emptyText: 'No podcasts yet. Use Edit podcasts to add some.' }}
            scroll={{ x: 520 }}
          />
        </>
      )}
    </Card>
  );
}

export function PlaylistDetail() {
  const { id } = useParams();
  const playlistId = Number(id);
  const validId = Number.isInteger(playlistId) && playlistId > 0;
  const { data: playlist, isLoading, error } = usePlaylist(validId ? playlistId : 0);
  const screens = useBreakpoint();
  const isMobile = !screens.md;
  const [isEditOpen, setIsEditOpen] = useState(false);

  const { run, isRunning } = useRunPlaylistWithFeedback();

  const backLink = (
    <Link to="/playlists">
      <ArrowLeftOutlined /> Playlists
    </Link>
  );

  if (!validId) {
    return (
      <Alert
        type="error"
        message="Playlist not found"
        description={<Space direction="vertical">{backLink}</Space>}
        showIcon
      />
    );
  }

  if (isLoading) {
    return <LoadingSpinner tip="Loading playlist..." />;
  }

  if (error || !playlist) {
    return (
      <Alert
        type="error"
        message="Failed to load playlist"
        description={
          <Space direction="vertical">
            <Text>{error ? getErrorMessage(error) : 'This playlist does not exist.'}</Text>
            {backLink}
          </Space>
        }
        showIcon
      />
    );
  }

  return (
    <div>
      <div style={{ marginBottom: 8 }}>{backLink}</div>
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
            {playlist.name}
            {playlist.kind === 'sleep' && (
              <SleepTag style={{ marginLeft: 8, verticalAlign: 'middle' }} />
            )}
          </Title>
          <Text type="secondary">
            {playlist.podcast_count} podcast{playlist.podcast_count !== 1 ? 's' : ''} ·{' '}
            {arrangementLabel(playlist)}
          </Text>
        </div>
        <Space wrap>
          <RunPlaylistButton
            playlist={playlist}
            onRun={(playlistId) => void run(playlistId)}
            running={isRunning(playlist.id)}
          />
          <Button icon={<EditOutlined />} onClick={() => setIsEditOpen(true)}>
            Edit
          </Button>
          {playlist.spotify_playlist_id && (
            <Button
              icon={<ExportOutlined />}
              href={spotifyPlaylistUrl(playlist.spotify_playlist_id) ?? undefined}
              target="_blank"
              rel="noopener noreferrer"
            >
              Open in Spotify
            </Button>
          )}
        </Space>
      </div>

      <Card title="Settings" style={{ marginBottom: 24 }}>
        <Descriptions column={isMobile ? 1 : 2} size="small">
          <Descriptions.Item label="Kind">
            {playlist.kind === 'sleep'
              ? "Sleep — only episodes you've already finished"
              : "Standard — episodes you haven't finished"}
          </Descriptions.Item>
          <Descriptions.Item label="Arrangement">{arrangementLabel(playlist)}</Descriptions.Item>
          {playlist.arrangement === 'by_date' && (
            <Descriptions.Item label="Direction">
              {dateDirectionLabel(playlist.date_direction)}
            </Descriptions.Item>
          )}
          <Descriptions.Item label="Default episodes">
            {episodeLimitLabel(playlist.default_episode_limit, playlist.kind)}
          </Descriptions.Item>
          <Descriptions.Item label="Take from">
            {pickFromLabel(playlist.default_pick_from)}
          </Descriptions.Item>
          <Descriptions.Item label="Enabled">
            {playlist.is_enabled ? (
              <Tag color="success">Enabled</Tag>
            ) : (
              <Space size={6}>
                <Tag color="default">Disabled</Tag>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  Never written to on Spotify until re-enabled
                </Text>
              </Space>
            )}
          </Descriptions.Item>
          <Descriptions.Item label="Last updated">
            <Space size={6} wrap>
              {playlist.last_updated_at ? (
                <Tooltip title={dayjs(playlist.last_updated_at).format('YYYY-MM-DD HH:mm:ss')}>
                  {dayjs(playlist.last_updated_at).fromNow()}
                </Tooltip>
              ) : (
                'Never'
              )}
              <LastRunTag playlist={playlist} />
            </Space>
            {playlist.last_run_error && playlist.last_run_status !== 'success' && (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {playlist.last_run_error}
                </Text>
              </div>
            )}
          </Descriptions.Item>
        </Descriptions>
      </Card>

      <PodcastsSection playlist={playlist} onEdit={() => setIsEditOpen(true)} />

      <PlaylistFormModal
        open={isEditOpen}
        playlist={playlist}
        onClose={() => setIsEditOpen(false)}
      />
    </div>
  );
}
