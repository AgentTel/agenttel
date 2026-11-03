        assert len(coord.recent_events()) == 1
        recent = coord.recent_messages()
        assert len(coord.recent_events()) == 100
