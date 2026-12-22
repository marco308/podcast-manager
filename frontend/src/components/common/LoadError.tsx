import { Alert, Button } from 'antd';
import { getErrorMessage } from '../../api';

interface LoadErrorProps {
  title: string;
  error: unknown;
  onRetry: () => void;
  retrying?: boolean;
  style?: React.CSSProperties;
}

// Shown in place of data that couldn't be loaded. Without it a failed request
// renders as an empty list or a count of 0, as if the data were gone
// (issue #441).
export function LoadError({ title, error, onRetry, retrying, style }: LoadErrorProps) {
  return (
    <Alert
      type="error"
      showIcon
      style={style}
      message={title}
      description={getErrorMessage(error)}
      action={
        <Button size="small" onClick={onRetry} loading={retrying}>
          Retry
        </Button>
      }
    />
  );
}
