import { Avatar, Space, Tag, Tooltip, Typography } from 'antd';

const { Text } = Typography;

interface PodcastCellProps {
  podcast: {
    name: string;
    publisher: string | null;
    image_url: string | null;
    is_sequential: boolean;
    missing_since?: string | null;
  };
  // Longest the name gets before it is cut off.
  nameWidth: number;
}

// A podcast in a playlist's table: artwork, name, tags and publisher.
export function PodcastCell({ podcast, nameWidth }: PodcastCellProps) {
  return (
    <Space size={8}>
      {podcast.image_url ? (
        <Avatar
          src={podcast.image_url}
          size={32}
          shape="square"
          style={{ borderRadius: 6, flexShrink: 0 }}
        >
          {podcast.name[0]}
        </Avatar>
      ) : null}
      <div style={{ minWidth: 0 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <Text ellipsis style={{ maxWidth: nameWidth }}>
            {podcast.name}
          </Text>
          {podcast.is_sequential && (
            <Tooltip title="Sequential: takes from the oldest unfinished episode unless overridden">
              <Tag color="blue" style={{ fontSize: 10, margin: 0 }}>
                SEQ
              </Tag>
            </Tooltip>
          )}
          {/* Still assigned, but the sync found it gone from the Spotify
              library, so the next build skips it (issue #240). */}
          {podcast.missing_since && (
            <Tooltip title="Not in your Spotify library any more — this show contributes no episodes, and will be removed from the app if it stays away">
              <Tag color="warning" style={{ fontSize: 10, margin: 0 }}>
                NOT ON SPOTIFY
              </Tag>
            </Tooltip>
          )}
        </div>
        {podcast.publisher && (
          <Text type="secondary" style={{ fontSize: 12 }} ellipsis>
            {podcast.publisher}
          </Text>
        )}
      </div>
    </Space>
  );
}
