import { Card, Row, Col, Statistic, Button, Space, Typography, Tag, Grid } from 'antd';
import {
  SyncOutlined,
  CustomerServiceOutlined,
  UnorderedListOutlined,
  ThunderboltOutlined,
  CheckCircleOutlined,
  ExportOutlined,
} from '@ant-design/icons';
import dayjs from 'dayjs';
import {
  usePodcasts,
  usePlaylists,
  useSyncPodcastsWithFeedback,
  useRunAllPlaylistsWithFeedback,
} from '../hooks';
import { LastRunTag, LoadError, LoadingSpinner, SleepTag } from '../components';
import { ruleSummary, spotifyPlaylistUrl } from '../utils/playlistLabels';

const { Title, Text } = Typography;
const { useBreakpoint } = Grid;

export function Dashboard() {
  const podcastsQuery = usePodcasts();
  const playlistsQuery = usePlaylists();
  const { data: podcasts } = podcastsQuery;
  const { data: playlists } = playlistsQuery;
  const { sync: handleSync, isPending: syncPending } = useSyncPodcastsWithFeedback();
  const { runAll: handleRunAll, isPending: runAllPending } = useRunAllPlaylistsWithFeedback();
  const screens = useBreakpoint();
  const isMobile = !screens.md;

  if (podcastsQuery.isLoading || playlistsQuery.isLoading) {
    return <LoadingSpinner tip="Loading dashboard..." />;
  }

  // Without both lists every figure below would be a 0 that isn't true.
  if (!podcasts || !playlists) {
    return (
      <LoadError
        title="Failed to load the dashboard"
        error={podcastsQuery.error ?? playlistsQuery.error}
        onRetry={() => {
          if (!podcasts) void podcastsQuery.refetch();
          if (!playlists) void playlistsQuery.refetch();
        }}
        retrying={podcastsQuery.isFetching || playlistsQuery.isFetching}
      />
    );
  }

  // Calculate stats
  const totalPodcasts = podcasts.length;
  const assignedPodcasts = podcasts.filter((p) => p.playlist_ids.length > 0).length;
  const unassignedPodcasts = totalPodcasts - assignedPodcasts;

  // Find last sync time
  const lastSyncedPodcast = podcasts
    .filter((p) => p.last_synced_at)
    .sort(
      (a, b) => new Date(b.last_synced_at!).getTime() - new Date(a.last_synced_at!).getTime()
    )[0];

  return (
    <div>
      <Title level={4} style={{ marginBottom: 16 }}>
        Dashboard
      </Title>

      {/* Quick Actions */}
      <Card
        title={isMobile ? 'Quick Actions' : undefined}
        style={{ marginBottom: 16 }}
        styles={{ body: { padding: isMobile ? 12 : 24 } }}
      >
        <Space
          direction={isMobile ? 'vertical' : 'horizontal'}
          style={{ width: isMobile ? '100%' : 'auto' }}
        >
          <Button
            type="primary"
            icon={<SyncOutlined spin={syncPending} />}
            onClick={handleSync}
            loading={syncPending}
            size={isMobile ? 'large' : 'middle'}
            block={isMobile}
          >
            {isMobile ? 'Sync Podcasts' : 'Sync Podcasts from Spotify'}
          </Button>
          <Button
            icon={<ThunderboltOutlined />}
            onClick={handleRunAll}
            loading={runAllPending}
            size={isMobile ? 'large' : 'middle'}
            block={isMobile}
          >
            Update All Playlists
          </Button>
        </Space>
      </Card>

      {/* Stats Cards */}
      <Row gutter={[isMobile ? 12 : 16, isMobile ? 12 : 16]}>
        <Col xs={24} sm={12} lg={6}>
          <Card styles={{ body: { padding: isMobile ? 16 : 24 } }}>
            <Statistic
              title="Total Podcasts"
              value={totalPodcasts}
              prefix={<CustomerServiceOutlined />}
              valueStyle={{ fontSize: isMobile ? 28 : 24 }}
            />
            {lastSyncedPodcast && (
              <Text type="secondary" style={{ fontSize: 12, display: 'block', marginTop: 8 }}>
                Last synced {dayjs(lastSyncedPodcast.last_synced_at).fromNow()}
              </Text>
            )}
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card styles={{ body: { padding: isMobile ? 16 : 24 } }}>
            <Statistic
              title="Assigned to Playlists"
              value={assignedPodcasts}
              suffix={`/ ${totalPodcasts}`}
              valueStyle={{
                color: assignedPodcasts === totalPodcasts ? '#52c41a' : '#1890ff',
                fontSize: isMobile ? 28 : 24,
              }}
            />
            {assignedPodcasts === totalPodcasts && totalPodcasts > 0 && (
              <Tag icon={<CheckCircleOutlined />} color="success" style={{ marginTop: 8 }}>
                All assigned!
              </Tag>
            )}
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card styles={{ body: { padding: isMobile ? 16 : 24 } }}>
            <Statistic
              title="Managed Playlists"
              value={playlists.length}
              prefix={<UnorderedListOutlined />}
              valueStyle={{ fontSize: isMobile ? 28 : 24 }}
            />
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card styles={{ body: { padding: isMobile ? 16 : 24 } }}>
            <Statistic
              title="Unassigned"
              value={unassignedPodcasts}
              valueStyle={{
                color: unassignedPodcasts === 0 ? '#52c41a' : '#faad14',
                fontSize: isMobile ? 28 : 24,
              }}
            />
            {unassignedPodcasts > 0 && (
              <Text type="secondary" style={{ fontSize: 12, display: 'block', marginTop: 8 }}>
                {unassignedPodcasts} podcast{unassignedPodcasts !== 1 ? 's' : ''} not in any
                playlist
              </Text>
            )}
          </Card>
        </Col>
      </Row>

      {/* Playlists Status */}
      {playlists.length > 0 && (
        <Card
          title="Playlist Status"
          style={{ marginTop: isMobile ? 16 : 24 }}
          styles={{ body: { padding: isMobile ? 12 : 24 } }}
        >
          <Row gutter={[isMobile ? 8 : 16, isMobile ? 8 : 16]}>
            {playlists.map((playlist) => (
              <Col xs={24} sm={12} lg={6} key={playlist.id}>
                <Card size="small" bordered styles={{ body: { padding: isMobile ? 12 : 16 } }}>
                  <Space direction="vertical" size={4} style={{ width: '100%' }}>
                    <Text strong style={{ fontSize: isMobile ? 15 : 14 }}>
                      {playlist.name}
                    </Text>
                    <Space size={4} wrap>
                      <Tag
                        color={playlist.default_episode_limit === 0 ? 'blue' : 'green'}
                        style={{ width: 'fit-content' }}
                      >
                        {ruleSummary(
                          playlist.default_episode_limit,
                          playlist.default_pick_from,
                          playlist.kind
                        )}
                      </Tag>
                      {playlist.kind === 'sleep' && <SleepTag />}
                    </Space>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {playlist.podcast_count} podcast{playlist.podcast_count !== 1 ? 's' : ''}
                    </Text>
                    <Space size={4} wrap>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {playlist.last_updated_at
                          ? `Updated ${dayjs(playlist.last_updated_at).fromNow()}`
                          : 'Never updated'}
                      </Text>
                      <LastRunTag playlist={playlist} />
                    </Space>
                    {!playlist.is_enabled && (
                      <Tag color="default" style={{ width: 'fit-content' }}>
                        Disabled
                      </Tag>
                    )}
                    {spotifyPlaylistUrl(playlist.spotify_playlist_id) && (
                      <a
                        href={spotifyPlaylistUrl(playlist.spotify_playlist_id) ?? undefined}
                        target="_blank"
                        rel="noopener noreferrer"
                        style={{ fontSize: 12 }}
                      >
                        Open in Spotify <ExportOutlined />
                      </a>
                    )}
                  </Space>
                </Card>
              </Col>
            ))}
          </Row>
        </Card>
      )}
    </div>
  );
}
