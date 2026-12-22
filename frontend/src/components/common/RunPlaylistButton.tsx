import { Button, Tooltip } from 'antd';
import { PlayCircleOutlined } from '@ant-design/icons';
import type { Playlist } from '../../types';

interface RunPlaylistButtonProps {
  playlist: Playlist;
  onRun: (playlistId: number) => void;
  running: boolean;
  size?: 'small' | 'middle';
  iconOnly?: boolean;
}

// Rebuilds one playlist now. Disabled playlists are never written to on
// Spotify, manual runs included (issue #239), and the backend refuses them
// with a 409.
//
// The span is the tooltip's trigger: antd 6 no longer wraps a disabled child,
// and a disabled <button> fires no mouse events. When it is disabled the span
// is focusable and carries the explanation, and the tooltip opens on focus
// too, so the reason reaches keyboard and screen-reader users as well as hover.
export function RunPlaylistButton({
  playlist,
  onRun,
  running,
  size = 'middle',
  iconOnly = false,
}: RunPlaylistButtonProps) {
  const enabled = playlist.is_enabled;
  return (
    <Tooltip
      title={enabled ? 'Run playlist' : 'Disabled — enable it to run it'}
      trigger={['hover', 'focus']}
    >
      <span
        style={{ display: 'inline-block', cursor: enabled ? undefined : 'not-allowed' }}
        tabIndex={enabled ? undefined : 0}
        role={enabled ? undefined : 'button'}
        aria-disabled={enabled ? undefined : true}
        aria-label={
          enabled ? undefined : `Run ${playlist.name}: unavailable, this playlist is disabled`
        }
      >
        <Button
          size={size}
          icon={<PlayCircleOutlined />}
          onClick={() => onRun(playlist.id)}
          loading={running}
          disabled={!enabled}
          style={enabled ? undefined : { pointerEvents: 'none' }}
          aria-hidden={enabled ? undefined : true}
          aria-label={enabled && iconOnly ? 'Run playlist' : undefined}
        >
          {!iconOnly && 'Run'}
        </Button>
      </span>
    </Tooltip>
  );
}
