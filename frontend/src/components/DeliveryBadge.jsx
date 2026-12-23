import { getDeliveryBadge } from '../utils/cricket'

export default function DeliveryBadge({ ball, size = 'md' }) {
    const { label, variant, ariaLabel } = getDeliveryBadge(ball)

    return (
        <span
            className={`delivery-badge delivery-badge--${variant} delivery-badge--${size}`}
            aria-label={ariaLabel}
            title={ariaLabel}
        >
            {label}
        </span>
    )
}
