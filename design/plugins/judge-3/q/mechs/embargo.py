def embargo(every):
    """Records and posts from another group reach you only at the next conference, every {every} ticks."""
    def sees(fact, seat, run):
        if fact["group"] in (None, run.group(seat)):
            return fact["tick"]
        return (fact["tick"] // every + 1) * every
    return {"sees": sees, "separates": True}
